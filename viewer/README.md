# X-ray detection viewer

Presenter GUI: FastAPI BFF + React SPA. The browser never calls KServe directly.

## Local run

```bash
# Terminal 1 — API (needs INFERENCE_ENDPOINT)
export INFERENCE_ENDPOINT=https://xray-detector-predictor-….apps.…
pip install -r viewer/backend/requirements.txt
cd /path/to/repo && PYTHONPATH=. uvicorn viewer.backend.app:app --reload --port 8080
```

```bash
# Terminal 2 — SPA (proxies /api to :8080)
cd viewer/frontend && npm install && npm run dev
```

## OpenShift

```bash
./openshift/viewer/apply.sh
```

Prints the Route URL when done.
