# Imagem experimental do atendimento, sem suporte comprovado ao despacho.
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml requirements.lock LICENSE ./
COPY attendance_core ./attendance_core
COPY wuzapi_attendance ./wuzapi_attendance
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home attendance && mkdir /data && chown attendance /data
USER attendance
ENV ATTENDANCE_MODELS=/data/models
ENTRYPOINT ["wuzapi-attendance"]
CMD ["--config", "/config/config.json", "--data", "/data"]
