"""What other packages may use. Every other module of core is private and can change at any time.

Importing a module of this package loads no FreezeReplay, OpenTelemetry SDK, Postgres driver, or MCP client.
While core is below 1.0, a change that breaks a name here needs a new minor version.
"""
