Test-only TLS material for `tests/unit/test_agent_api.py`: two self-signed
certificates (P-256, valid for 100 years) and their keys. `cert.pem` is the
supervisor's; `other-cert.pem` stands in for a server the agent has not pinned.
They protect nothing and are used on the loopback address only.
