# Security

## Report a weakness

Report it privately with GitHub: open the **Security** tab of this repository and choose **Report a vulnerability**. Do not open a public issue. Say which version you used, what an attacker can do, and how to repeat it. Leave out real credentials and data of real systems.

## Supported versions

Only the newest release gets security fixes. This is an early version, so a fix can need a change of your settings.

## Security model

- **The model is not trusted.** It can only call tools that read, and a repair must pass your policy. A text in a log or an alert can still mislead its diagnosis.
- **Repairs are separate.** Only the remediator changes your system. It checks your policy, and by default it changes nothing. It has its own database role, and the other services cannot write an action, an approval, or a policy check.
- **The console and the alert intake have no login.** They listen on `127.0.0.1` and refuse web pages of other sites. Do not open them to a network without a proxy that has a login.
- **Tools use your access.** Give the worker accounts that can only read, and only what it needs.
- **Data leaves your network** when you use the model of a provider: alerts, logs, and the results of tools. [docs/security.md](docs/security.md) lists what goes where and what is hidden.

A weakness is, for example, a way around the policy or an approval, a change to a system through a tool that should only read, or a web page that reaches the console. A wrong diagnosis is a bug, so report it as an issue.
