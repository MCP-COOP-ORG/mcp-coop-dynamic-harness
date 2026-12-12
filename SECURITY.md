# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `main` (`0.2.x` / MCP 2+) | ✅ Yes |
| Legacy CLI (`< 0.2.0`) | ❌ No (archived) |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

We use **GitHub Private Vulnerability Reporting** to handle disclosures safely:

1. Go to the repository's **Security** tab → **Advisories** → **Report a vulnerability**.
2. Provide a clear description of the vulnerability, reproduction steps, and potential impact.
3. We will acknowledge receipt within **72 hours** and work with you on a coordinated fix and disclosure timeline.

## Security Model & Hardening Checklist

- **Local Development (`AUTH_MODE=dev`):** `docker/docker-compose.yml` binds all ports (`8787`, `54329`, `63799`) strictly to `127.0.0.1` (loopback only). Never expose `AUTH_MODE=dev` to a public network.
- **Cloud Production (`AUTH_MODE=oauth`):**
  - Enforces default-deny JWT authentication on `/mcp` and `/api/hooks/*`.
  - Requires a cryptographically strong `JWT_SECRET` (≥ 32 bytes) and HTTPS `PUBLIC_BASE_URL`.
  - Validates `iss`, `aud`, and `ALLOWED_JWT_ALGORITHMS` (`HS256`), enforces PKCE `S256`, and sanitizes `X-Forwarded-*` headers.
  - Redacts sensitive fields in hook telemetry logs before persistence.
