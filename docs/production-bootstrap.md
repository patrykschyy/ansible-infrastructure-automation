# Production bootstrap

Use this profile for a fresh Ubuntu 24.04 server. No Kubernetes or KVM tasks are included. Keep the existing dev inventory and main branch unchanged until review.

## Initial access (Mac control node)

Create the administrative account using the provider console if needed, set its password, and grant sudo membership. Copy the existing public key (never the private key) and verify the host fingerprint against the provider console. Configure a local SSH alias `malaga` with the actual address, user `sakadmin`, and the actual IdentityFile. No real address or credential is required in the repository.

```sh
ssh -o BatchMode=yes malaga
sudo -v
exit
ansible-galaxy collection install -r requirements.yml
ansible-inventory -i inventories/prod/hosts.yml --graph
ansible-playbook -i inventories/prod/hosts.yml playbooks/ping.yml --limit malaga
ansible -i inventories/prod/hosts.yml malaga -b -K -m ansible.builtin.command -a whoami
```

If needed, the bootstrap playbook installs an existing public key using an already working privileged SSH session; for a new account set its sudo password via console. Example: `BOOTSTRAP_PUBLIC_KEY="$HOME/.ssh/id_rsa.pub" ansible-playbook -i inventories/prod/hosts.yml playbooks/bootstrap.yml --limit malaga -K`. Use the real .pub path.

## Base deployment

Keep the console open. Do not execute against the default dev inventory.

```sh
ansible-playbook -i inventories/prod/hosts.yml site.yml --syntax-check
ansible-playbook -i inventories/prod/hosts.yml site.yml --limit malaga --list-tasks
ansible-playbook -i inventories/prod/hosts.yml site.yml --limit malaga -K -e confirm_base_deploy=true
```

Use `--tags shell` to apply only the terminal environment. Initial fresh-host check mode is not reliable for dependent package/service tasks; use a disposable VM for full integration testing. Review results and do not continue on failure. This playbook installs Docker and starts Nginx; it does not deploy applications or change SSH/firewall settings. A full distribution upgrade is an explicit separate maintenance action. Check /var/run/reboot-required and schedule reboot manually.

## Security and application recovery

Verify public-key login and sudo from a second terminal before hardening SSH. Keep public SSH open until an independent Tailscale connection works; register the new Tailscale node using `sudo tailscale up` and update the local SSH alias to the new tailnet address before applying any Tailscale-only rules. Inspect effective sshd configuration with `sudo sshd -T`. Do not assume a late-numbered drop-in overrides cloud-init.

Docker published ports can bypass UFW. Bind HTTP backends to loopback or a private network; never publish PostgreSQL. Do not start recovered n8n with active workflows or live credentials until isolated validation and restoration are complete. Existing n8n deployment expects a docker-capable user and must be adapted to root-managed Compose, not run as-is. Reuse the original encryption key during recovery. Restore PostgreSQL from verified logical dumps rather than old physical PGDATA.

Run the existing security-check playbook after deployment. Local journal retention is not offsite monitoring. External alerts and offsite backup credentials must be provisioned separately. Never commit secrets, actual production .env files, private keys or database dumps.
