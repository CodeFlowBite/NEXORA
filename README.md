# NEXORA

## Local
```
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # llena DATABASE_URL
python -m scripts.seed      # crea tablas + datos de demo
uvicorn app.main:app --reload
```
Revisa http://localhost:8000/health y http://localhost:8000/

## Render
Conecta el repo (Blueprint con render.yaml) y llena las variables marcadas
como secretas. Webhook de CoDi: `POST {PUBLIC_BASE_URL}/webhooks/codi`.
