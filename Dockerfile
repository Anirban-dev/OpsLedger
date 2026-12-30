FROM python:3.13-slim
RUN useradd -m -u 1000 app
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY kb kb
COPY static static
# Bake the embedding model into the image so a cold start never depends on a download.
RUN python -c "from app.kb import load_embedder; load_embedder()" && mkdir -p data && chown -R app data
USER app
# .env is not in the image. Set the AI_* and MODEL values on the host, or use: docker run --env-file .env
ENV PORT=7860
EXPOSE 7860
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port $PORT"]
