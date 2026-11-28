# Auto-deploy on chococlaw

A systemd timer on the VPS checks GitHub `master` every 5 minutes. When it moves, the script installs exactly that commit into `~/line-connector/venv` (as `chococlaw`), restarts `line-connector`, and checks that the service is active and the local API answers. If not, it reinstalls the previous commit and alerts. A commit that failed is not retried; the next merge is.

The VPS only reads the public repo, so GitHub holds no key to the server.

Files:
- `line-connector-autodeploy.sh` → `/usr/local/sbin/line-connector-autodeploy` (root, 755)
- `line-connector-autodeploy.service`, `.timer` → `/etc/systemd/system/`
- optional `/etc/line-connector-autodeploy.env` (root, 600): `SLACK_WEBHOOK_URL=https://hooks.slack.com/...`
- state: `/var/lib/line-connector-autodeploy/{deployed-sha,failed-sha}`

Logs: `journalctl -u line-connector-autodeploy`. Stop: `sudo systemctl disable --now line-connector-autodeploy.timer`.
