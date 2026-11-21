import base64
import json
import logging
import os
import re
from pathlib import Path
import secrets
from typing import Annotated, Literal
from urllib.parse import urlsplit
import uuid

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalogProvider
from fastmcp.utilities.types import Image
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import JSONResponse

from .auth import APIKeys, private_text
from .backend import Backend, load_operations, redact, segment, unpack

log = logging.getLogger("wuzapi_mcp")
Identifier = Annotated[str, Field(min_length=1, max_length=200)]
Phone = Annotated[str, Field(pattern=r"^(?:\+?[0-9]{6,15}|[0-9]+(?::[0-9]+)?@(?:s\.whatsapp\.net|lid|g\.us))$")]


def http_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.password is not None or parsed.username is not None
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("URL HTTP(S) absoluta, sem credenciais, é obrigatória")
    return value


# WuzAPI resolves DNS and follows its own media and preview fetch paths.
# Only inline media may cross this boundary.
MEDIA_FIELDS = {
    "/chat/send/audio": ("Audio",),
    "/chat/send/buttons": ("Image",),
    "/chat/send/document": ("Document",),
    "/chat/send/image": ("Image",),
    "/chat/send/sticker": ("Sticker", "PngThumbnail"),
    "/chat/send/video": ("Video", "JpegThumbnail"),
    "/group/photo": ("Image",),
}
INLINE_MEDIA = re.compile(r"data:[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/]+={0,2}")


def destination_blocked(method, path):
    return path.startswith("/chat/download") or (
        method != "GET" and (
            path.startswith(("/admin/", "/session/s3/", "/session/proxy"))
            or (path == "/webhook" and method != "DELETE")
        )
    )


def fetch_policy(method, path, body):
    if destination_blocked(method, path):
        raise ToolError("Operação indisponível pela política de destinos do MCP")
    # Go JSON decoding accepts case variants. Reject duplicate aliases as well.
    fields = {key.casefold(): value for key, value in (body or {}).items()}
    if len(fields) != len(body or {}):
        raise ToolError("Campos duplicados no payload")
    if path == "/chat/send/text" and fields.get("linkpreview", False) is not False:
        raise ToolError("Prévia de link indisponível pela política de destinos do MCP")

    def inline(value):
        if not isinstance(value, str) or not INLINE_MEDIA.fullmatch(value):
            raise ToolError("A operação exige mídia inline em data URL base64")

    for field in MEDIA_FIELDS.get(path, ()):
        if field.lower() in fields:
            inline(fields[field.lower()])
    if path == "/chat/send/carousel":
        cards = fields.get("cards")
        if not isinstance(cards, list) or not cards:
            raise ToolError("Cards inválidos")
        for card in cards:
            images = [value for key, value in card.items() if key.casefold() == "image"] if isinstance(card, dict) else []
            if len(images) != 1:
                raise ToolError("Card exige uma imagem inline")
            inline(images[0])


class Button(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["reply", "cta_url", "cta_call", "copy", "voice_call"]
    title: str = Field(min_length=1, max_length=20)
    id: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=2048)
    phone_number: str | None = Field(default=None, pattern=r"^\+?[0-9]{6,15}$")
    copy_code: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="after")
    def valid_action(self):
        if not self.title.strip() or any(ord(c) < 32 for c in self.title):
            raise ValueError("Título do botão inválido")
        required = {"cta_url": "url", "cta_call": "phone_number", "copy": "copy_code"}
        if self.type in required and not getattr(self, required[self.type]):
            raise ValueError(f"Botão {self.type} exige {required[self.type]}")
        if self.url is not None:
            http_url(self.url)
        return self


def create_server(backend: Backend, keys: APIKeys, operations=None, schemas=None) -> FastMCP:
    reviewed = {(op["method"], op["path"]): op for op in load_operations()}
    operations = reviewed.values() if operations is None else [
        op for op in operations if (op["method"], op["path"]) in reviewed
    ]
    schemas = schemas if schemas is not None else json.loads(Path(__file__).with_name("operations.json").read_text()).get("schemas", {})
    skill = Skill.from_package("wuzapi_mcp", "skills/wuzapi-mcp")
    mcp = FastMCP(
        "WuzAPI MCP", version="0.1.0", auth=keys, mask_error_details=True,
        instructions=skill.files["SKILL.md"].decode("utf-8"),
        providers=[SkillCatalogProvider([skill])],
    )

    async def authorize(scope: str, instance_id: str | None = None):
        access = get_access_token()
        current = await keys.verify_token(access.token) if access else None
        if not current or scope not in current.scopes:
            raise ToolError(f"Acesso negado: escopo {scope} necessário")
        instances = current.claims.get("instances", [])
        if instance_id is not None and "*" not in instances and instance_id not in instances:
            raise ToolError("Acesso negado a esta instância")
        if scope == "admin" and "*" not in instances:
            raise ToolError("Administração global exige acesso a todas as instâncias")
        return current

    async def instance_request(scope, instance_id, method, path, body=None, query=None):
        await authorize(scope, instance_id)
        fetch_policy(method, path, body)
        result = await backend.instance_request(instance_id, method, path, body, query)
        log.info("Operação de instância concluída")
        return result

    async def send(instance_id, path, payload, message_id):
        payload["Id"] = message_id or uuid.uuid4().hex.upper()
        try:
            return await instance_request("send", instance_id, "POST", path, payload)
        except ToolError as exc:
            attempt = f" ID gerado para a tentativa: {payload['Id']}." if message_id is None else ""
            raise ToolError(f"{exc}.{attempt} Não reenvie sem verificar o resultado.") from None

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request):
        return JSONResponse({"status": "ok"})

    @mcp.tool(annotations={"readOnlyHint": True})
    async def get_usage_guide(section: Literal["overview", "messages", "administration", "operations"] = "overview") -> str:
        """Leia antes da primeira operação WhatsApp. Retorna a skill oficial e suas referências.

        overview orienta formatos e autorização; messages detalha mídia/cards;
        administration cobre instâncias/pareamento; operations cobre manutenção.
        Não envia mensagens nem altera a instância. Também disponível via skill://wuzapi-mcp/.
        """
        await authorize("read")
        filename = "SKILL.md" if section == "overview" else f"references/{section}.md"
        return skill.files[filename].decode("utf-8")

    @mcp.tool(annotations={"readOnlyHint": True})
    async def health() -> dict:
        """Consulta a saúde do WuzAPI, sem enviar mensagens."""
        await authorize("read")
        return redact(await backend.request("GET", "/health"), (backend.admin_token,))

    @mcp.tool(annotations={"readOnlyHint": True})
    async def list_instances() -> list[dict]:
        """Lista instâncias permitidas e seus estados. Nunca revela tokens ou QR Codes."""
        access = await authorize("read")
        users = unpack(await backend.request("GET", "/admin/users"))
        if not isinstance(users, list):
            raise ToolError("Resposta incompatível de listagem de instâncias")
        allowed = access.claims["instances"]
        known_secrets = (backend.admin_token, *(
            user["token"] for user in users
            if isinstance(user, dict) and isinstance(user.get("token"), str)
        ))
        return [redact(user, known_secrets) for user in users
                if isinstance(user, dict) and ("*" in allowed or user.get("id") in allowed)]

    @mcp.tool()
    async def create_instance(name: Annotated[str, Field(min_length=1, max_length=100)]) -> dict:
        """Cria instância com token forte gerado internamente. Exige escopo admin."""
        await authorize("admin")
        token = secrets.token_urlsafe(32)
        result = await backend.request("POST", "/admin/users", body={"name": name, "token": token,
                                                                    "events": "Message,ReadReceipt"})
        return redact(result, (backend.admin_token, token))

    @mcp.tool()
    async def session(instance_id: Identifier, action: Literal["status", "connect", "disconnect", "logout"],
                      confirmed: bool = False) -> dict:
        """Consulta ou controla sessão. Logout exige confirmed=true e novo pareamento posterior.

        confirmed é declaração de autorização do chamador, não uma aprovação humana independente.
        """
        if action == "logout" and not confirmed:
            raise ToolError("Logout exige autorização explícita e confirmed=true")
        method = "GET" if action == "status" else "POST"
        body = {"Immediate": True} if action == "connect" else ({} if method == "POST" else None)
        return await instance_request("read" if action == "status" else "write", instance_id,
                                      method, f"/session/{action}", body)

    @mcp.tool()
    async def pairing_code(instance_id: Identifier, phone: Annotated[str, Field(pattern=r"^[0-9]{6,15}$")]) -> dict:
        """Gera código temporário para parear o telefone informado. Conecte a sessão primeiro."""
        return await instance_request("write", instance_id, "POST", "/session/pairphone", {"Phone": phone})

    @mcp.tool()
    async def pairing_qr(instance_id: Identifier) -> Image:
        """Retorna QR Code como imagem MCP. Se o cliente não exibir imagens, use pairing_code."""
        await authorize("write", instance_id)
        token = await backend.instance_token(instance_id)
        result = unpack(await backend.request("GET", "/session/qr", token=token))
        qr = result.get("QRCode", "")
        if not qr.startswith("data:image/png;base64,"):
            raise ToolError("QR Code indisponível; conecte a sessão ou consulte status")
        try:
            return Image(data=base64.b64decode(qr.split(",", 1)[1], validate=True), format="png")
        except ValueError:
            raise ToolError("QR Code inválido recebido do WuzAPI") from None

    @mcp.tool(annotations={"destructiveHint": True})
    async def delete_instance(instance_id: Identifier, confirmed: bool = False,
                              preserve_devices: bool = False) -> dict:
        """Exclui permanentemente instância, histórico e mídias. Exige admin e confirmed=true.

        preserve_devices preserva credenciais dos dispositivos e não desvincula o telefone.
        Sem essa opção, tenta logout remoto e remove as credenciais da instância.
        """
        await authorize("admin", instance_id)
        if not confirmed:
            raise ToolError("Exclusão exige autorização explícita e confirmed=true")
        mode = "preserve-devices" if preserve_devices else "full"
        return redact(await backend.request("DELETE", f"/admin/users/{segment(instance_id)}/{mode}"),
                      (backend.admin_token,))

    @mcp.tool()
    async def send_text(instance_id: Identifier, phone: Phone,
                        text: Annotated[str, Field(min_length=1, max_length=65536)],
                        link_preview: bool = False,
                        message_id: Annotated[str | None, Field(max_length=128, pattern=r"^[!-~]+$")] = None) -> dict:
        """Envia texto autorizado. link_preview deve ser false pela política de destinos.

        Consulte get_usage_guide antes da primeira operação nesta sessão.
        Aceita telefone com DDI, JID ou grupo. Não repita automaticamente após timeout.
        """
        return await send(instance_id, "/chat/send/text",
                          {"Phone": phone, "Body": text, "LinkPreview": link_preview}, message_id)

    @mcp.tool()
    async def send_buttons(instance_id: Identifier, phone: Phone,
                           text: Annotated[str, Field(min_length=1, max_length=1024)],
                           buttons: Annotated[list[Button], Field(min_length=1, max_length=10)],
                           footer: Annotated[str, Field(max_length=200)] = "",
                           image: Annotated[str | None, Field(max_length=24_000_000)] = None,
                           envelope: Literal["original", "fork", "viewonce"] = "original",
                           message_id: Annotated[str | None, Field(max_length=128, pattern=r"^[!-~]+$")] = None) -> dict:
        """Envia botões, inclusive mistos: reply, cta_url, cta_call, copy e voice_call.

        Consulte get_usage_guide; use o link no botão sem repeti-lo no texto por padrão.
        title tem até 20 caracteres. URL exige url; ligação exige phone_number;
        copiar exige copy_code. image aceita mídia inline em data URL base64.
        original foi validado no teste real; outros envelopes e voice_call são experimentais.
        Limites locais não garantem exibição pelo WhatsApp. Exige autorização de envio.
        """
        payload = {"Phone": phone, "Body": text, "Buttons": [b.model_dump(exclude_none=True) for b in buttons],
                   "Footer": footer, "Envelope": envelope}
        if image:
            payload["Image"] = image
        return await send(instance_id, "/chat/send/buttons", payload, message_id)

    @mcp.tool()
    async def configure_webhook(instance_id: Identifier, url: str,
                                events: list[str] | None = None) -> dict:
        """Configuração de destinos de webhook está bloqueada no MCP."""
        await authorize("write", instance_id)
        raise ToolError("Configuração de webhook indisponível pela política de destinos do MCP")

    @mcp.tool(annotations={"readOnlyHint": True})
    async def api_operations(search: str = "", offset: Annotated[int, Field(ge=0)] = 0,
                              limit: Annotated[int, Field(ge=1, le=100)] = 30) -> dict:
        """Descobre endpoints adicionais, parâmetros e payloads: mídia, grupos, enquetes, histórico etc.

        Leia get_usage_guide antes da primeira operação nesta sessão.
        Passe method/path_template retornados para api_call. Catálogo vem do código oficial.
        """
        access = await authorize("read")
        matches = [op for op in operations if search.lower() in json.dumps(op, ensure_ascii=False).lower()
                   and not destination_blocked(op["method"], op["path"])
                   and (not op["path"].startswith("/admin/")
                        or ("admin" in access.scopes and "*" in access.claims["instances"]))]
        return {"total": len(matches), "operations": matches[offset:offset + limit]}

    @mcp.tool(annotations={"destructiveHint": True})
    async def api_call(method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"], path_template: str,
                       instance_id: str | None = None, path_params: dict[str, str] | None = None,
                       query: dict[str, str | int | bool] | None = None,
                       body: dict | None = None, confirmed: bool = False) -> dict:
        """Executa endpoint JSON do catálogo, sem aceitar URL externa ou cabeçalhos de autenticação.

        Consulte get_usage_guide para formatos e limitações antes de operar.
        Toda alteração exige confirmed=true e autorização prévia do usuário.
        confirmed declara autorização do chamador; não é aprovação humana independente.
        Multipart de gravação de voz não é suportado; áudio JSON está disponível.
        """
        operation = next((op for op in operations if op["method"] == method and op["path"] == path_template), None)
        if not operation:
            raise ToolError("Endpoint não consta do catálogo; consulte api_operations")
        if operation.get("multipart_only"):
            raise ToolError("Endpoint multipart não suportado; use /chat/send/audio com JSON")
        if method != "GET" and not confirmed:
            raise ToolError("Alteração exige autorização explícita e confirmed=true")
        policy = reviewed[method, path_template]
        query_fields = {p["name"] for p in policy.get("parameters", []) if p["in"] == "query"}
        if set(query or {}) - query_fields or (method == "GET" and body is not None):
            raise ToolError("Parâmetro não permitido para a operação")
        expected_params = set(re.findall(r"\{([^{}]+)\}", path_template))
        if set(path_params or {}) != expected_params:
            raise ToolError("Parâmetros de caminho inválidos")
        path = path_template
        for key, value in (path_params or {}).items():
            path = path.replace("{" + key + "}", segment(value))
        if path_template.startswith("/admin/"):
            await authorize("admin")
            fetch_policy(method, path, body)
            return redact(await backend.request(method, path, query=query), (backend.admin_token,))
        if path == "/health":
            return await health()
        if not instance_id:
            raise ToolError("instance_id é obrigatório")
        if path == "/chat/send/text" and not any(key.casefold() == "linkpreview" for key in (body or {})):
            body = {**(body or {}), "LinkPreview": False}
        sends = path.startswith("/chat/send/") or path in {"/chat/react", "/status/set/text", "/chat/poll/vote"}
        scope = "send" if sends else ("read" if method == "GET" else "write")
        return await instance_request(scope, instance_id, method, path, body, query)

    @mcp.tool(annotations={"readOnlyHint": True})
    async def api_schema(name: str) -> dict:
        """Consulta schema pelo nome final de #/definitions/ ou #/components/schemas/."""
        await authorize("read")
        if name not in schemas:
            raise ToolError("Schema não encontrado; consulte a documentação do WuzAPI")
        return schemas[name]

    return mcp


def main():
    load_dotenv(os.environ.get("WUZAPI_MCP_ENV_FILE", ".env"), override=False)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # HTTP client INFO records include complete URLs and query strings.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").disabled = True
    backend = Backend(os.environ.get("WUZAPI_BASE_URL", "http://127.0.0.1:8081"),
                      private_text(Path(os.environ["WUZAPI_ADMIN_TOKEN_FILE"])))
    keys = APIKeys(Path(os.environ["MCP_CLIENTS_FILE"]),
                   os.environ.get("MCP_PUBLIC_URL", "http://127.0.0.1:8082"))
    source = Path(os.environ.get("WUZAPI_SOURCE_DIR", "")) / "mcp-operations.json"
    catalog = json.loads(source.read_text()) if source.is_file() else None
    server = create_server(backend, keys, catalog["operations"] if catalog else None,
                           catalog.get("schemas", {}) if catalog else None)
    public_url = urlsplit(os.environ.get("MCP_PUBLIC_URL", "http://127.0.0.1:8082"))
    allowed_hosts = ["127.0.0.1:*", "localhost:*"]
    allowed_origins = []
    if public_url.scheme == "https" and public_url.hostname:
        allowed_hosts.append(public_url.netloc)
        allowed_origins.append(f"https://{public_url.netloc}")
    server.run(transport="http", host=os.environ.get("MCP_HOST", "127.0.0.1"),
               port=int(os.environ.get("MCP_PORT", "8082")), path="/mcp", stateless_http=True,
               allowed_hosts=allowed_hosts, allowed_origins=allowed_origins, show_banner=False)


if __name__ == "__main__":
    main()
