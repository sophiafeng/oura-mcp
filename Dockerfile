FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY oura_server.py remote_auth.py ./
ENV OURA_TOKEN_FILE=/data/oura_tokens.json AUTH_STATE_FILE=/data/auth_state.json PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-W", "ignore::DeprecationWarning", "oura_server.py"]
