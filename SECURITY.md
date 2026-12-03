# Security Policy

## Reporting a vulnerability

Please don't open a public issue. Use **Security → Report a vulnerability** on
this repository. You'll get an acknowledgement within 3 working days.

## Design notes

* **Secrets:** `GEMINI_API_KEY` and `BBV_ACCESS_CODE` come from the environment or Secret Manager and are never logged.
* **Cost abuse:** a shared access code, a cap on parallel voice sessions and on session length. Audio is only streamed while the noise gate is open.
* **WebSocket:** same-origin only, hello message within 10 s, 64 KB frame cap, PCM frames validated, text messages length-capped.
* **Agent safety:** the model can't write directly. Writes require a confirmation carrying the latest draft version, and warnings (credit limit, stock, new customer, overpayment) need explicit owner approval. Every write is audit-logged.
* **Web:** strict CSP without inline scripts, `Permissions-Policy: microphone=(self)`, `X-Frame-Options: DENY`, `nosniff`, no referrer. Model output is rendered as text only.
* **Partner data:** opt-in per shop, keyed-hash shop ids, no customer-level fields, areas with fewer than 5 shops excluded in the views, raw table reachable only through authorized views.
