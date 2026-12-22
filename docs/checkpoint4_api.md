# Research experiments API (checkpoint 4)

The API router is mounted in the main FastAPI application. Interactive request
and response schemas are available at `/docs` (Swagger UI).

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/info` | Service and supported model information |
| `GET` | `/experiments` | Filtered and paginated experiment list |
| `GET` | `/experiments/{experiment_id}/metrics` | Metrics for one experiment |
| `GET` | `/experiments/compare` | Compare two experiments by metric (default `micro_f1`) |
| `POST` | `/forward` | Run saved/live place extraction |
| `POST` | `/experiments` | Create and queue an experiment (editor only) |
| `DELETE` | `/experiments/{experiment_id}` | Delete an owned run (editor only) |

All endpoints except `/info` require a Bearer token. Creating and deleting
experiments additionally require the `editor` role. JWT issuance and validation
are supplied by the authentication module/task; the router exposes
`get_current_actor` as the dependency integration point.

## curl examples

```bash
# Service information
curl -s http://localhost:8000/info

# List completed POI experiments with pagination
curl -s 'http://localhost:8000/experiments?dataset_version=reels-117-v1&status=completed&kind=poi_eval&limit=20&offset=0' \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN'

# Read metrics
curl -s 'http://localhost:8000/experiments/00000000-0000-4000-8000-000000000002/metrics' \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN'

# Compare micro-F1 values
curl -s 'http://localhost:8000/experiments/compare?left_id=00000000-0000-4000-8000-000000000001&right_id=00000000-0000-4000-8000-000000000002&metric=micro_f1' \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN'

# Forward request using the saved result
curl -s http://localhost:8000/forward \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"publication":"Deo6s-wMczX","model_id":"glm-5.3-flash","mode":"saved"}'

# Create (queue) an experiment; editor token required
curl -s -X POST http://localhost:8000/experiments \
  -H 'Authorization: Bearer YOUR_EDITOR_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"dataset_version":"reels-117-v1","config":{"kind":"poi_eval","protocol":"reviewed_aliases"}}'

# Delete an owned experiment; editor token required
curl -i -X DELETE 'http://localhost:8000/experiments/EXPERIMENT_UUID' \
  -H 'Authorization: Bearer YOUR_EDITOR_TOKEN'
```

## Error semantics

- `400` — semantically invalid request (for example, comparing an experiment
  with itself, or incompatible metric units).
- `401` — missing or invalid authentication token.
- `403` — authenticated viewer attempts an editor-only operation, or attempts
  to delete another user's run.
- `404` — experiment, saved forward result, or requested metric was not found.
- `422` — request schema or query parameter validation failed.
- `503` — store or forward model is not configured/available.
