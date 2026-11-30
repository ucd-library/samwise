# local-dev-argonath

Open WebUI only, for testing the PDF remediation tool (`open-webui/tools/pdf_remediation.py`)
against prod. Open WebUI uses prod LiteLLM; the tool calls argonath's remediation service
(argonath repo `services/remediation`, deployed in `argonath-prod`). Needs VPN.

## Start / stop

```bash
cmds/local-dev-argonath/start.sh
cmds/local-dev-argonath/stop.sh      # add -v to also wipe Open WebUI data
```

`start.sh`:
1. bails if any other docker compose project is running, or if 8080 is taken;
2. checks `.env` has `OPENAI_API_KEY` (a prod LiteLLM key);
3. port-forwards argonath-prod `svc/samwise-bridge` to `localhost:3100` in the background using
   `~/.kube/argonath-prod-microk8s-config`. It fetches that kubeconfig from Secret Manager if
   it is missing, and does not change your current kubectl or gcloud context. The forward
   restarts if it drops. Its pid and log are in `.run/`;
4. runs `docker compose up -d` (project `samwise-argonath`) and checks Open WebUI can reach the service.

Override with `ARGONATH_KUBECONFIG`, `ARGONATH_CONTEXT`, `ARGONATH_NAMESPACE` or
`SAMWISE_ARGONATH_COMPOSE_PROJECT`.

## First run

Log in at http://localhost:8080, then go to Workspace > Tools and import
`open-webui/tools/pdf_remediation.py`. Set the valves:
- `ARGONATH_URL=http://host.docker.internal:3100`
- `API_KEY=` the `samwise=<key>` value from argonath-prod's `samwise-bridge-api-keys` secret
  (also kept as `ARGONATH_API_KEY` in `.env`)

Enable the tool on a model, upload a PDF in a chat, and ask for it to be made accessible.
Each PDF runs as its own `workspace_pdf_remediation` job in argonath's Dagster.

## Notes

- To work on the service itself, run it locally from the argonath repo (see
  `services/remediation/README.md`) and point `ARGONATH_URL` at it instead.
- Open WebUI uses SQLite in the `open-webui` volume.
- Runs land in prod cask under `/workspace/<you>/remediation-*`. Delete test runs when done
  (ask the tool to keep them 0 days).
