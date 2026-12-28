# Runbook: Firefly III + PostgreSQL 17 + Data Importer

- **Warstwa / Repo:** `homelab-infra` (`~/projects/homelab-infra`, gałąź `feat/firefly-iii`)
- **Host / Zakres:** `g580` (Ubuntu Server 24.04 LTS, Tier 1 `*.home.konzi.dev`), wdrożenie z `Arch PC`
- **Autorstwo:** Koncepcja i weryfikacja: **KonZi** | Implementacja / dokumentacja: **Antigravity**

> [!IMPORTANT]
> **Kolejność wdrożenia (SecOps najpierw):** Zgodnie z ADR-013 i planem w `~/life/budget/ARCHITECTURE.md` najpierw wykonaj pilną aktualizację **Cudy TR3000** (`OpenWrt 25.12.6 → 25.12.7`, `GHSA-788h-w5m4-j5xv`, CVSS `9.8`), a dopiero potem uruchom wdrożenie **Firefly III**.

---

## 1. Cel i zakres

Wdrożenie prywatnego systemu budżetu domowego **Firefly III (`v6.7.24`)**, dedykowanej bazy **PostgreSQL (`17.12-alpine`)** oraz **Firefly III Data Importer (`v2.3.12`)** wyłącznie po **Tailscale** za reverse proxy **Caddy**:

- **`https://budget.home.konzi.dev`** — panel WWW **Firefly III** i REST API dla **Waterfly III** na `S22+`
- **`https://import.home.konzi.dev`** — **Data Importer** (CSV + **Enable Banking** / PSD2 dla Banku Pekao)
- **Backup 3-2-1:** surowy katalog `/srv/stacks/firefly/pgdata` wykluczony z Restic; atomowy zrzut logiczny wykonuje hak `/etc/restic/pre-backup.d/20-firefly-pg-dump.sh` → `/srv/backups/postgres/firefly.sql` (`0600`)
- **Automaty 0-tokenowe na hoście:** `/usr/local/bin/firefly-jobs` uruchamiany przez `firefly-cron.timer` (`03:00`) i `firefly-autoimport.timer` (`08:00`, `20:00`) z cichym *no-op* na Dzień 1, edge-triggered alertami/recovery na **ntfy** (`alerts`) oraz przypomnieniem o wygasającej zgodzie PSD2 (`reminders`)

Poza zakresem tej gałęzi (Etap 2 i 3): worker OCR paragonów (Gemini API), read-only MCP/CLI oraz widget w **Homepage**.

---

## 2. Wymagania wstępne

- Wykonana łatka SecOps na **Cudy TR3000** (`OpenWrt 25.12.6 → 25.12.7`)
- Dostęp SSH po **Tailscale** z **Arch PC** do `g580` (`ssh g580`)
- Klucz prywatny `age` i narzędzie `sops` na **Arch PC** (do edycji `~/ops/secops/homelab/g580.sops.yml`)
- Konto i aplikacja w **Enable Banking** (opcjonalne na sam start kontenerów — można podpiąć w Kroku 5)

---

## 3. Kroki wdrożenia z Arch PC

### Krok 1 — Przełączenie na gałąź `feat/firefly-iii`

```bash
cd ~/projects/homelab-infra
git fetch --all
git checkout feat/firefly-iii
```

### Krok 2 — Wygenerowanie 4 wymaganych sekretów

```bash
openssl rand -hex 32   # firefly_db_password (64 znaki)
openssl rand -hex 16   # firefly_app_key (DOKŁADNIE 32 znaki)
openssl rand -hex 16   # firefly_static_cron_token (DOKŁADNIE 32 znaki)
openssl rand -hex 16   # firefly_auto_import_secret (32 znaki)
```

### Krok 3 — Zapis wpisów w Bitwardenie (standard 10 pól)

Zapisz oba wpisy w folderze **`02-Infra-Dev-API`** przed szyfrowaniem w SOPS:

```text
Typ: Note
Item name: Firefly III Stack Secrets (g580)
Folder: 02-Infra-Dev-API
Username: —
Password: —
Auth key: —
Autofill options URL: —
Notes: Sekrety stosu Firefly III + Data Importer na g580. Zaszyfrowane w ~/ops/secops/homelab/g580.sops.yml (homelab-infra, rola firefly).
Master password re-prompt: TAK
+Add Field:
- firefly_db_password (Hidden): <HEX_64_ZNAKÓW>
- firefly_app_key (Hidden): <HEX_32_ZNAKI>
- firefly_static_cron_token (Hidden): <HEX_32_ZNAKI>
- firefly_auto_import_secret (Hidden): <HEX_32_ZNAKI>
```

*(Wpis `Login` `Firefly III (g580)` uzupełnij w Kroku 5 przy rejestracji konta na `https://budget.home.konzi.dev`.)*

```text
Typ: Login
Item name: Firefly III (g580)
Folder: 02-Infra-Dev-API
Username: <TWÓJ_EMAIL_LOGOWANIA>
Password: <wygenerowane silne hasło>
Auth key: <sekret TOTP / w Ente Auth / Brak>
Autofill options URL: https://budget.home.konzi.dev
Notes: Główne konto użytkownika Firefly III na g580 (dostęp wyłącznie po Tailscale).
Master password re-prompt: NIE
+Add Field: Brak
```

### Krok 4 — Zaszyfrowanie sekretów w `SOPS + age`

```bash
sops ~/ops/secops/homelab/g580.sops.yml
```

Dopisz wymagane klucze zgodnie z `ansible/inventory/group_vars/all/secrets.yml.example`:

```yaml
firefly_db_password: "<HEX_64_ZNAKÓW>"
firefly_app_key: "<HEX_32_ZNAKI>"
firefly_static_cron_token: "<HEX_32_ZNAKI>"
firefly_auto_import_secret: "<HEX_32_ZNAKI>"
```

Zacommituj i wypchnij zmianę w prywatnym repo `~/ops` po sprawdzeniu `git status`.

### Krok 5 — Lint, dry-run i wdrożenie Ansible

```bash
cd ~/projects/homelab-infra/ansible
ansible-lint --offline --profile production
ansible-playbook playbooks/site.yml --tags caddy,firefly --check --diff -K
ansible-playbook playbooks/site.yml --tags caddy,firefly -K
ansible-playbook playbooks/site.yml --tags caddy,firefly -K   # kontrola idempotencji (changed=0)
```

---

## 4. Testy odbiorcze i weryfikacja

- [ ] Kontenery działają i są `healthy`, a baza jest odizolowana wyłącznie w `firefly_firefly_internal`:
  ```bash
  docker ps --filter "name=firefly"
  docker inspect -f '{{.Name}} -> {{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' firefly firefly-db firefly-importer
  ```
- [ ] Endpointy HTTPS odpowiadają `200 OK` po Tailscale przez Caddy:
  ```bash
  curl -fsS https://budget.home.konzi.dev/health && echo
  curl -fsS https://import.home.konzi.dev/health && echo
  ```
- [ ] Atomowy zrzut PostgreSQL działa i ma uprawnienia `0600`:
  ```bash
  sudo /etc/restic/pre-backup.d/20-firefly-pg-dump.sh
  sudo ls -lh /srv/backups/postgres/firefly.sql
  sudo head -n 15 /srv/backups/postgres/firefly.sql
  ```
- [ ] Hostowe timery są aktywne, a ręczny start `cron` i `autoimport` przechodzi czysto (Day-1 `autoimport` zwraca `INFO: ... skipping autoimport` z kodem `0`):
  ```bash
  systemctl list-timers firefly-cron.timer firefly-autoimport.timer
  sudo systemctl start firefly-cron.service firefly-autoimport.service
  journalctl -u firefly-cron.service -u firefly-autoimport.service -n 30 --no-pager
  ```
- [ ] Po potwierdzeniu wszystkich testów scal `feat/firefly-iii` do `main` (`--ff-only`) i usuń gałąź roboczą.

---

## 5. Konfiguracja Dzień 1 (po wdrożeniu)

1. Otwórz `https://budget.home.konzi.dev`, utwórz konto główne, zapisz dane w Bitwardenie (`Firefly III (g580)`) i skonfiguruj konta/kategorie/Bills zgodnie z `~/life/budget/START-2027.md`.
2. W **Opcje → Profil → OAuth / Dostęp zdalny** utwórz **Personal Access Token** (pod Data Importer) oraz osobny token dla **Waterfly III** na `S22+` (połączony po Tailscale do `https://budget.home.konzi.dev`).
3. Na `https://import.home.konzi.dev` połącz **Bank Pekao** przez **Enable Banking** (albo dodaj `firefly_importer_access_token`, `firefly_enable_banking_app_id` i wieloliniowy `firefly_enable_banking_private_key` do `g580.sops.yml` i ponownie uruchom `site.yml --tags firefly -K`).
4. Wyeksportowaną konfigurację `.json` zapisz w `/srv/stacks/firefly/import/` — od kolejnego przebiegu `firefly-autoimport.timer` (`08:00` / `20:00`) import i monitoring wygasania zgody PSD2 (≤ 7 dni przed `valid_until`) ruszą automatycznie.

---

## 6. Rollback i Disaster Recovery

- **Szybkie cofnięcie:** zatrzymaj stos (`cd /srv/stacks/firefly && docker compose down`), wyłącz timery (`sudo systemctl disable --now firefly-cron.timer firefly-autoimport.timer`) i ustaw `firefly_enabled: false` w `vars.yml` (usunięcie snippetu `60-firefly.caddy` i reload Caddy).
- **Odtworzenie po awarii:** sekrety z Bitwardena (`Firefly III Stack Secrets (g580)`) / `g580.sops.yml`; dane bazy z `/srv/backups/postgres/firefly.sql` (w backupie **Restic** na Google Drive) oraz załączniki paragonów z `/srv/stacks/firefly/upload`.
