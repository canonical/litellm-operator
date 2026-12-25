# Requirements: Pass-through endpoints

## Why

Some model servers answer an API that is not OpenAI-compatible, such as a decision model's `/v1/systemone`. Their clients should still reach them through the proxy, with the same keys, so the model servers stay private and their credentials stay in the proxy.

## Stories

- **US-1 (P1)**: An operator needs the proxy to forward a route to a model server unchanged, so clients reach an API LiteLLM does not model through the proxy's one address. Motivates FR-001, FR-004.
- **US-2 (P1)**: An operator needs the forwarded route to require the master key or a virtual key, and to send the model server its own key from the secret, so the model server stays reachable only through the proxy. Motivates FR-002, FR-003.

## Requirements

- **FR-001**: WHERE pass-through endpoints are configured, THE SYSTEM SHALL forward each request to an endpoint's path to its target address with the request's method, body and query unchanged, and return the target's response.
- **FR-002**: THE SYSTEM SHALL refuse a request to a pass-through endpoint that carries neither the master key nor a valid virtual key.
- **FR-003**: WHERE a pass-through endpoint names a credential, THE SYSTEM SHALL send the target that credential from the secret as its bearer token, in place of the caller's key, and SHALL NOT write its value to config, status or logs.
- **FR-004**: IF a pass-through endpoint has no path of plain segments, has a target that is not an http or https address, repeats another endpoint's path, names a credential the secret does not hold, or has another field, THEN THE SYSTEM SHALL block the unit with a message naming the problem.

## Success Criteria

- **SC-001**: 100% of requests without a LiteLLM key to a pass-through endpoint are refused, in the unit and integration suites.
- **SC-002**: 0 credential values appear in the rendered configuration file, in the unit suite.

## Assumptions

- LiteLLM 1.108 or later, whose pass-through endpoints accept `auth: true` without an enterprise license, and resolve `os.environ/` references in their headers.

## Out of Scope

- Spend tracking on pass-through endpoints. It would need a price per request for each endpoint.
