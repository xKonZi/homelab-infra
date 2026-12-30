# `homelab-infra`

Deklaratywna konfiguracja domowego serwera **Lenovo G580** (Ubuntu Server 24.04 LTS) zarządzana za pomocą **Ansible** i **Docker Compose**.

Projekt stanowi fundament infrastruktury **Etapów W0–W1** pod lekkie usługi produkcyjne 24/7 (`PROD`) oraz centralnego hosta agentowego działającego wyłącznie po Wi-Fi i bez dostępu administracyjnego do routera.

Repozytorium dokumentuje realne, działające środowisko (case study) utrzymywane na prywatnym sprzęcie — dlatego nazwy hostów, usług czy domen pozostają autentyczne zamiast sztucznej anonimizacji. Jednocześnie konfiguracja pozostaje parametryzowalna: wartości specyficzne dla instancji są wydzielone w `ansible/inventory/group_vars/all/vars.yml`, inwentarz buduje się lokalnie z `ansible/inventory/hosts.yml.example`, a sekrety są dostarczane z zewnątrz w zaszyfrowanej formie (`SOPS + age`), dzięki czemu role i stosy można bez problemu zaadaptować pod własny serwer.

---

## Sprzęt i ograniczenia (stan Etapów W0–W1)

- **Serwer:** Lenovo G580 — Intel Core i7-3720QM (4C/8T), 8 GB DDR3 (`2x 4 GB`), **250 GB SATA SSD** (docelowy `1 TB HDD` dojdzie później w zatoce caddy jako osobny punkt montowania `/mnt/hdd`), karta Wi-Fi Intel Centrino Advanced-N 6205, wyłączona NVIDIA GT 710M.
- **Sieć:** wyłącznie Wi-Fi, brak przekierowania portów i statycznego DHCP na routerze -> pełna komunikacja prywatna przez **Tailscale (`MagicDNS`)**.
- **Zasilanie:** nowa bateria skonfigurowana jako UPS (tryb ochrony ogniw `conservation_mode`, bezpieczne wyłączanie systemu przy `<= 20%` na baterii, komenda diagnostyczna `power-status`). Brak LUKS na dysku oraz brak automatycznych restartów po aktualizacjach minimalizują ryzyko zablokowanego startu po zaniku zasilania.

---

## Architektura (Etapy W0–W1)

| Obszar | Rozwiązanie |
| :--- | :--- |
| **System bazowy** | Ubuntu Server 24.04 LTS (`g580`, użytkownik `konzi`, strefa `Europe/Warsaw`) |
| **Dyski (SSD 250 GB)** | LVM bez LUKS (`ubuntu-vg`): `60G` `/` (instalator), `50G` `/var/lib/docker`, `60G` `/srv`, ~`50G` rezerwy w VG |
| **Laptop jako serwer** | Zamknięta klapa ignorowana (`systemd-logind`), `consoleblank=60`, `iwlwifi power_save=0`, `thermald`, `zram` (`min(ram / 2, 4096)`, `zstd`) |
| **Zasilanie / UPS** | Trwały `conservation_mode` (`ideapad_acpi` przez `systemd-tmpfiles`), strażnik `battery-ups-guard.timer` (`systemctl poweroff` przy `<= 20%` na baterii), komenda `power-status` |
| **Sieć i hardening** | **Zero Trust po Wi-Fi:** UFW `deny incoming` w LAN, utwardzone OpenSSH (`00-hardening.conf`, tylko klucze, bez roota, `AllowTcpForwarding local` pod *Connect over SSH*) wyłącznie na `tailscale0` |
| **Aktualizacje** | `unattended-upgrades` dla łatek bezpieczeństwa, **bez** automatycznego rebootu |
| **Kontenery** | Oficjalne repo Docker CE + `docker-compose-plugin`, rotacja logów (`10m` x 3), `live-restore: true` |
| **Host agentowy (W1)** | Natywny `language_server` 24/7 bez GUI/`Xvfb` (`systemd --user` + `linger`, dynamiczny wrapper, limity cgroup RAM `2G`/`3G`), Antigravity CLI `agy` (`~/.local/bin/agy`) + timer `konzi-token-telemetry.timer` (co `615s`, `--with-quota` do lustra `/var/lib/homelab-health/tokens.json`), narzędzia `gh`/`jq`/`nodejs`/`pipx`/`python3-venv`/`ripgrep`, katalogi `~/projects`, `~/ops`, `~/life` |
| **Backupy** | `Restic` + `rclone` na Google Drive (`homelab-backups/g580/restic`), ścieżki `/srv`, `/etc`, `/home/<user>` (z wykluczeniem cache, `.antigravity-hub-server` i surowego `pgdata`), generyczne haki `/etc/restic/pre-backup.d/`, szyfrowanie po stronie klienta, codzienny `systemd timer` (`03:30`) |
| **Sekrety (W2.0)** | `SOPS + age` (`community.sops`), zaszyfrowany plik `~/ops/secops/homelab/g580.sops.yml` w prywatnym repo `ops`, klucz prywatny wyłącznie na Arch PC (zero sekretów i ciphertextu w publicznym repo) |
| **Reverse proxy (W2.1)** | `Caddy` (`caddy:2.11-alpine` + `caddy-dns/cloudflare`), certyfikat wildcard `*.home.konzi.dev` (Let's Encrypt DNS-01), nasłuch wyłącznie na `tailscale0` (`80/443`), drop-in `wait-tailscale.conf` w Dockerze, sieć `proxy`, modularny `conf.d/` |
| **Powiadomienia (W2.2)** | `ntfy` (`binwiederhier/ntfy:v2.38.3`, non-root, `read_only`, `deny-all`, za `ntfy.home.konzi.dev`), 3 tematy (`alerts`, `jobs`, `reminders`), wspólny nadajnik `homelab-notify`, alerty z odwołaniami (*recovery*) dla `Restic`, `UPS Guard` (histereza `5/5 min`), `homelab-healthcheck` oraz przypominajka `Weekly Reflect` (`20:00`) |
| **Kalendarz i kontakty (W2.3)** | `Radicale` (`tomsquest/docker-radicale:3.9.3.1`, non-root `1000:1000`, `read_only`, `cap_drop: ALL`, `mem_limit: 128m`, za `cal.home.konzi.dev` + przekierowania `/.well-known`), autoryzacja `htpasswd + bcrypt` (`radicale_users` w `SOPS`), least-privilege ACL `from_file` (`owner_only` dla `konzi` + wąskie konto serwisowe `radicale-sync`), trzy 0-tokenowe timery `systemd` (`radicale-carddav-sync`, `radicale-wsiz-sync`, `radicale-vikunja-sync`), płaskie pliki pod `/srv` objęte backupem Restic |
| **Zadania (W2.4)** | `Vikunja` (`vikunja/vikunja:2.8.0`) + `postgres:17.12-alpine` (`read_only`, `cap_drop: ALL`, odizolowana sieć `vikunja_internal`, za `tasks.home.konzi.dev`), Model 1 Sub15 (bez rejestracji, bez CalDAV, bez SMTP), logiczny zrzut `pg_dump` przez hak `/etc/restic/pre-backup.d/10-vikunja-pg-dump.sh` |
| **Budżet (`life/budget`)** | `Firefly III` (`fireflyiii/core:version-6.7.24`) + `postgres:17.12-alpine` (`read_only`, `cap_drop: ALL`, odizolowana sieć `firefly_internal`, za `budget.home.konzi.dev`) + `firefly-receipts` (FastAPI + PostgreSQL 17 + Pillow + mini-UI Lookout Twilight, `read_only`, `mem_limit: 256m`, za `receipts.home.konzi.dev`), logiczne zrzuty `pg_dump` obu baz przez hak `/etc/restic/pre-backup.d/20-firefly-pg-dump.sh`, 0-tokenowy runner `firefly-jobs` (`firefly-cron.timer`) z alertami na `ntfy` |
| **Control Plane REST API (Etap 0)** | `homelab-api` (Python stdlib na gnieździe Unix `/run/homelab-api/api.sock`, izolowany użytkownik `homelab-api`, limit `64M` RAM, bez otwartych portów TCP), za `api.home.konzi.dev` i wewnętrznym mostem Caddy `8081`; autoryzacja Bearer, status `g580` (RAM, dyski, UPS, lustro healthchecka Restic/Hub), telemetria tokenów i quoty Antigravity (`GET /v1/tokens`, bez treści promptów), lista urządzeń z `tailscale status --json`, WoL dla Arch PC z trybem szybkim pod zegarek + powiadomieniem zwrotnym `ntfy` |
| **Dashboard (Etap 0)** | `Homepage` (`ghcr.io/gethomepage/homepage:v2.10.0`, non-root `1000:1000`, `read_only`, `cap_drop: ALL`, `mem_limit: 256m`, bez `docker.sock`), za `pulse.home.konzi.dev`; kontrolki sprzętu z `homelab-api`, karta **AI / Antigravity** (tokeny `5h`/`24h`, cache `7d`, quota), statusy HTTP usług oraz natywny widget `Vikunja` v2 |

---

## Mapa poddomen Tier 1 (`*.home.konzi.dev`)

Wszystkie usługi prywatne działają wyłącznie po **Tailscale** za wspólnym wildcardowym certyfikatem Let's Encrypt (`*.home.konzi.dev`) w **Caddy** (ADR-012):

| Poddomena | Rola | Usługa / Backend | Stan |
| :--- | :--- | :--- | :--- |
| `ntfy.home.konzi.dev` | Powiadomienia push | `ntfy` (`stacks/ntfy`) | Produkcja (W2.2) |
| `cal.home.konzi.dev` | Kalendarz CalDAV i kontakty CardDAV | `Radicale` (`stacks/radicale`) | Produkcja (W2.3) |
| `tasks.home.konzi.dev` | Zadania i terminy | `Vikunja` (`stacks/vikunja`) | Produkcja (W2.4) |
| `budget.home.konzi.dev` | Budżet osobisty i API dla Waterfly III | `Firefly III` (`stacks/firefly`) | Gałąź `feat/firefly-iii` |
| `receipts.home.konzi.dev` | OCR paragonów (Gemini) i podział ze współlokatorami | `firefly-receipts` (`stacks/firefly/receipts`) | Gałąź `feat/firefly-iii` |
| `api.home.konzi.dev` | Centralne REST API sterowania i statusu | `homelab-api` (`systemd` + Unix socket) | Etap 0 (`homelab_api`) |
| `pulse.home.konzi.dev` | Ekran startowy / dashboard homelabu | `Homepage` (`stacks/homepage`) | Etap 0 (`homepage`) |
| `status.home.konzi.dev` | Lekki endpoint testowy / rezerwa pod monitoring | `00-status.caddy` (rezerwa np. pod `Uptime Kuma`) | Zaślepka TLS |

---

## Struktura repozytorium

```text
homelab-infra/
├── README.md
├── .gitignore
├── docs/
│   ├── w0-ubuntu-install-runbook.md     # Ręczna instalacja Ubuntu 24.04 LTS na G580
│   ├── w0-verification-checklist.md     # Testy odbiorcze po wdrożeniu Etapu W0
│   ├── w1-agent-host-runbook.md         # Wdrożenie hosta agentowego 24/7 (Etap W1)
│   ├── w1-verification-checklist.md     # Testy odbiorcze Etapu W1
│   ├── w1-audit-report.md               # Raport z 7-dniowego audytu workflowu W1 (GO dla W2)
│   ├── w2-4-vikunja-runbook.md          # Wdrożenie, weryfikacja i konfiguracja Sub15 dla Vikunji (W2.4)
│   ├── firefly-iii-runbook.md           # Wdrożenie Firefly III, firefly-receipts (Model Live) i backupów
│   ├── w2-stage0-control-plane-runbook.md # Wdrożenie i testy Etapu 0 (homelab-api + Homepage)
│   └── w2-sub15-ergonomics.md           # Blueprint ergonomii Sub15 dla Radicale, CardDAV i Vikunji
├── ansible/
│   ├── ansible.cfg
│   ├── requirements.yml
│   ├── files/.gitkeep                   # Miejsce na lokalny, ignorowany rclone.conf
│   ├── inventory/
│   │   ├── hosts.yml.example
│   │   └── group_vars/all/
│   │       ├── vars.yml
│   │       └── secrets.yml.example
│   ├── playbooks/
│   │   ├── bootstrap.yml                # Faza 1 (po LAN): base + storage + tailscale
│   │   └── site.yml                     # Faza 2 i utrzymanie (po Tailscale): pełny stan + hardening + Docker + agent_host + backup
│   └── roles/
│       ├── base/
│       ├── power/
│       ├── storage/
│       ├── tailscale/
│       ├── security/
│       ├── docker/
│       ├── agent_host/
│       ├── backup/
│       ├── caddy/
│       ├── firefly/
│       ├── homelab_api/
│       ├── homepage/
│       ├── ntfy/
│       ├── radicale/
│       └── vikunja/
└── stacks/
    ├── README.md                        # Zasady Zero Trust i indeks stosów Docker Compose (Etap W2)
    ├── caddy/                           # Faza W2.1: Caddy + Cloudflare DNS-01 (wildcard *.home.konzi.dev)
    │   ├── Dockerfile
    │   ├── compose.yml
    │   ├── Caddyfile
    │   ├── .env.example
    │   └── conf.d/
    │       ├── 00-status.caddy
    │       ├── 10-ntfy.caddy
    │       ├── 20-radicale.caddy
    │       ├── 30-vikunja.caddy
    │       ├── 40-homelab-api.caddy
    │       ├── 50-homepage.caddy
    │       └── 60-firefly.caddy
    ├── firefly/                         # Budżet (Model Live): Firefly III + PostgreSQL 17 + firefly-receipts
    │   ├── compose.yml
    │   ├── .env.example
    │   └── receipts/                    # FastAPI + PostgreSQL 17 + Pillow + Lookout Twilight Mini-UI
    ├── homepage/                        # Etap 0: Dashboard KonZi Pulse (pulse.home.konzi.dev)
    │   ├── compose.yml
    │   └── .env.example
    ├── ntfy/                            # Faza W2.2: prywatny serwer powiadomień push (ntfy.home.konzi.dev)
    │   ├── compose.yml
    │   └── server.yml.example
    ├── radicale/                        # Faza W2.3: serwer CalDAV/CardDAV (cal.home.konzi.dev)
    │   ├── compose.yml
    │   └── config
    └── vikunja/                         # Faza W2.4: Vikunja + PostgreSQL 17 (tasks.home.konzi.dev)
        ├── compose.yml
        └── .env.example
```

---

## Szybki start (Etap W0 w 2 fazach + W1)

1. Zainstaluj bazowy system na Lenovo G580 zgodnie z [docs/w0-ubuntu-install-runbook.md](docs/w0-ubuntu-install-runbook.md).
2. Na stacji roboczej (Arch PC) zainstaluj wymagane kolekcje Ansible (`ansible-galaxy collection install -r ansible/requirements.yml`) oraz przygotuj konfigurację i sekrety:
   - `ansible/inventory/hosts.yml` (lokalne, nieśledzone przez Git — na bazie `hosts.yml.example`)
   - `~/ops/secops/homelab/g580.sops.yml` (zaszyfrowane przez `SOPS + age` w prywatnym repo `ops` według schematu `ansible/inventory/group_vars/all/secrets.yml.example`)
   - `ansible/files/rclone.conf` (lokalne, nieśledzone przez Git — token OAuth dla Google Drive z własnym klientem `Desktop app` z Google Cloud i zakresem `drive.file`)
3. **Faza 1 (po tymczasowym IP w LAN):** uruchom `bootstrap.yml`, aby skonfigurować system bazowy, wolumeny LVM i zainstalować Tailscale:
   ```bash
   cd ansible
   ansible-playbook playbooks/bootstrap.yml -e ansible_host=<LAN_IP> -K
   ```
4. **Spięcie tunelu:** zaloguj się na G580, uruchom `sudo tailscale up`, autoryzuj węzeł i zweryfikuj `ssh g580` z Arch PC.
5. **Faza 2 (wyłącznie po Tailscale):** uruchom pełny, idempotentny playbook `site.yml` (utwardza SSH/UFW, instaluje Docker CE, środowisko `agent_host` i konfiguruje backupy Restic):
   ```bash
   ansible-playbook playbooks/site.yml -K
   ```
6. Zweryfikuj wszystkie punkty z [docs/w0-verification-checklist.md](docs/w0-verification-checklist.md) (w tym test odtwarzania pliku przez Restic).
7. **Etap W1 (host agentowy 24/7):** skonfiguruj pierwsze połączenie OAuth, usługę `antigravity-hub.service` i rozszerzony backup zgodnie z [docs/w1-agent-host-runbook.md](docs/w1-agent-host-runbook.md) oraz zweryfikuj wszystkie punkty z [docs/w1-verification-checklist.md](docs/w1-verification-checklist.md).

---

## Autorstwo

- **KonZi (`Konrad`)**: architektura systemu (W0–W2, ADR-012), decyzje projektowe (LVM bez LUKS, Zero Trust na `tailscale0`, dwufazowy bootstrap, strategia backupów i haków pre-backup, headless host agentowy 24/7, 3 Tiery sieciowe, kontrakt powiadomień W2.2, Model 1 Sub15 oraz specyfikacje W2.3 i W2.4), ręczna implementacja zmian w Ansible (W1) i konfiguracji Cloudflare DNS/API + SOPS oraz plików stosów `stacks/caddy/` (W2.1) i `stacks/ntfy/` (W2.2), przeglądy kodu, wdrożenie na sprzęcie i pełne testy odbiorcze.
- **Antigravity**: wygenerowanie struktury bazowych ról W0, współprojektowanie architektury W1–W2, zadań/handlerów ról `agent_host`, `caddy`, `ntfy`, `radicale`, `vikunja` i `firefly`, rozszerzenia roli `backup` o haki pre-backup, drop-inu `wait-tailscale`, reguł UFW, integracji alertów W1 (`Restic`, `UPS Guard`, `healthcheck`, przypominajka `Weekly Reflect`), skryptu `firefly-jobs`, plików stosów `stacks/radicale/` (W2.3), `stacks/vikunja/` (W2.4) i `stacks/firefly/` + snippetów Caddy oraz dokumentacji roboczej pod nadzorem i według specyfikacji KonZiego.
