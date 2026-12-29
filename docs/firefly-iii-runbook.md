# Runbook: Firefly III + firefly-receipts (Model Live)

- **Warstwa / Repo:** `homelab-infra` (gałąź `main`)
- **Host / Zakres:** `g580` (`budget.home.konzi.dev`, `receipts.home.konzi.dev`)
- **Autorstwo:** Koncepcja i weryfikacja: **KonZi** | Implementacja / dokumentacja: **Antigravity**

## 1. Cel i zakres

Stos wdraża prywatną domenę budżetową **life/budget** w zatwierdzonym **Modelu Live** (Etap 1 + Etap 2 razem, bez **Data Importera** i bez **Enable Banking**):

- **Firefly III** (`fireflyiii/core:version-6.7.24`) + dedykowany **PostgreSQL 17** (`postgres:17.12-alpine`, izolowana sieć `firefly_internal`) za `https://budget.home.konzi.dev`.
- **firefly-receipts** (FastAPI + PostgreSQL 17 + Pillow + mini-UI **Lookout Twilight**) za `https://receipts.home.konzi.dev` — OCR paragonów przez **Gemini API Free Tier** (`gemini-3.5-flash-lite` z automatycznym ~60 s retry i modelami zapasowymi `gemini-3.1-flash-lite` oraz `gemini-flash-lite-latest`), walidacja sumy, 1-klik **ntfy** dla paragonów solo oraz kafelki podziału na 3 osoby z księgowaniem *Withdrawal + Transfer* i skompresowanym załącznikiem JPEG. Osobna baza `firefly_receipts` i odizolowana rola w istniejącym kontenerze `firefly-db` (bez prawa `CONNECT` do bazy `firefly`).
- **Backup 3-2-1:** atomowe zrzuty logiczne `pg_dump` obu baz realizowane przez hak `/etc/restic/pre-backup.d/20-firefly-pg-dump.sh` do `/srv/backups/postgres/firefly.sql` oraz `/srv/backups/postgres/firefly-receipts.sql` (katalog tymczasowy `pending/` wykluczony z Restic).
- **Cron dzienny:** hostowy timer `firefly-cron.timer` (`03:00`) uruchamiający 0-tokenowy runner `/usr/local/bin/firefly-jobs cron --notify-on-error` z retry transportowym i alertami/recovery na `ntfy`.

## 2. Wymagania wstępne

- Dostęp SSH po **Tailscale** do `g580` oraz działający węzeł sterujący Ansible + `SOPS + age` na **Arch PC** (`ssh arch`).
- Wpisy w **Bitwarden Cloud (EU)** w folderze `02-Infra-Dev-API` oraz zaszyfrowane klucze w `~/ops/secops/homelab/g580.sops.yml`.
- Aktywne stosy bazowe na `g580`: `caddy` (wildcard `*.home.konzi.dev`), `ntfy` oraz `backup` (`Restic`).
- Do aktywacji Etapu 2 OCR (Dzień 1b): darmowy klucz **Gemini API** z **Google AI Studio** oraz token **Personal Access Token** z **Firefly III**.

## 3. Kroki wdrożenia

### Krok 1 — Wygenerowanie sekretów na Arch PC

```bash
echo "firefly_db_password:            $(openssl rand -hex 32)"
echo "firefly_receipts_db_password:   $(openssl rand -hex 32)"
echo "firefly_app_key:                $(openssl rand -hex 16)"
echo "firefly_static_cron_token:      $(openssl rand -hex 16)"
echo "firefly_receipts_api_token:     $(openssl rand -hex 32)"
echo "firefly_receipts_action_secret: $(openssl rand -hex 32)"
```

*(Długości wymagane przez asercje Ansible: `firefly_db_password >= 32`, `firefly_receipts_db_password >= 32`, `firefly_app_key == 32`, `firefly_static_cron_token == 32`, `firefly_receipts_api_token >= 32`, `firefly_receipts_action_secret >= 32`.)*

### Krok 2 — Wpisy w Bitwarden (komplet 10 pól, folder `02-Infra-Dev-API`)

```text
Typ: Note
Item name: Firefly III Stack Secrets (g580)
Folder: 02-Infra-Dev-API
Username: —
Password: —
Auth key: —
Autofill options URL: —
Notes: Sekrety stosu Firefly III + firefly-receipts (Model Live) na g580. Zaszyfrowane w ~/ops/secops/homelab/g580.sops.yml (homelab-infra, rola firefly).
Master password re-prompt: TAK
+Add Field:
- firefly_db_password (Hidden): <HEX_64_ZNAKÓW>
- firefly_receipts_db_password (Hidden): <HEX_64_ZNAKÓW>
- firefly_app_key (Hidden): <HEX_32_ZNAKI>
- firefly_static_cron_token (Hidden): <HEX_32_ZNAKI>
- firefly_receipts_api_token (Hidden): <HEX_64_ZNAKÓW>
- firefly_receipts_action_secret (Hidden): <HEX_64_ZNAKÓW>
- firefly_receipts_gemini_api_key (Hidden): <KLUCZ_GOOGLE_AI_STUDIO_LUB_PUSTE_DO_DNIA_1B>
- firefly_receipts_firefly_token (Hidden): <PAT_FIREFLY_LUB_PUSTE_DO_DNIA_1B>
- firefly_receipts_participants (Hidden): <Ja,Współlokator1,Współlokator2>
```

*(Wpis `Login` utwórz przy pierwszym logowaniu na `https://budget.home.konzi.dev`.)*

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

### Krok 3 — Zaszyfrowanie sekretów w `SOPS + age`

```bash
sops ~/ops/secops/homelab/g580.sops.yml
```

Dopisz wymagane (oraz opcjonalne, jeśli już je masz) klucze zgodnie z `ansible/inventory/group_vars/all/secrets.yml.example`:

```yaml
firefly_db_password: "<HEX_64_ZNAKÓW>"
firefly_receipts_db_password: "<HEX_64_ZNAKÓW>"
firefly_app_key: "<HEX_32_ZNAKI>"
firefly_static_cron_token: "<HEX_32_ZNAKI>"
firefly_receipts_api_token: "<HEX_64_ZNAKÓW>"
firefly_receipts_action_secret: "<HEX_64_ZNAKÓW>"
# Opcjonalnie (Dzień 1b — OCR i podział):
# firefly_receipts_gemini_api_key: "<KLUCZ_GEMINI_API>"
# firefly_receipts_firefly_token: "<PAT_FIREFLY_III>"
# firefly_receipts_participants: "<Ja,Współlokator1,Współlokator2>"
```

Zacommituj i wypchnij zmianę w prywatnym repo `~/ops` po sprawdzeniu `git status`.

### Krok 4 — Lint, dry-run i wdrożenie Ansible (z Arch PC)

```bash
cd ~/projects/homelab-infra
git fetch origin && git checkout main && git pull --ff-only
cd ansible
ansible-lint --offline --profile production
ansible-playbook playbooks/site.yml --tags backup,caddy,firefly --check --diff -K
ansible-playbook playbooks/site.yml --tags backup,caddy,firefly -K
ansible-playbook playbooks/site.yml --tags backup,caddy,firefly -K   # test idempotencji (changed=0)
```

## 4. Testy odbiorcze i weryfikacja

- [ ] Kontenery działają i są `healthy`, a baza jest odizolowana wyłącznie w `firefly_firefly_internal`:
  ```bash
  docker ps --filter "name=firefly"
  docker inspect -f '{{.Name}} -> {{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' firefly firefly-db firefly-receipts
  ```
- [ ] Endpointy HTTPS odpowiadają `200 OK` po Tailscale przez Caddy:
  ```bash
  curl -fsS https://budget.home.konzi.dev/health && echo
  curl -fsS https://receipts.home.konzi.dev/health && echo
  ```
- [ ] Testy negatywne autoryzacji w `firefly-receipts` (oba powinny zwrócić `401`):
  ```bash
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://receipts.home.konzi.dev/api/receipts
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://receipts.home.konzi.dev/api/receipts/1/quick-approve
  ```
- [ ] Atomowe zrzuty PostgreSQL obu baz działają i mają uprawnienia `0600`:
  ```bash
  sudo /etc/restic/pre-backup.d/20-firefly-pg-dump.sh
  sudo ls -lh /srv/backups/postgres/firefly.sql /srv/backups/postgres/firefly-receipts.sql
  ```
- [ ] Izolacja bazy w `firefly-db` — rola `firefly_receipts` **nie może** połączyć się z bazą `firefly` (oczekiwany błąd `permission denied for database "firefly"`):
  ```bash
  docker exec -e PGPASSWORD="<FIREFLY_RECEIPTS_DB_PASSWORD>" firefly-db psql -U firefly_receipts -d firefly -c "SELECT 1;"
  ```
- [ ] Hostowy timer `firefly-cron.timer` jest aktywny, a ręczny start zwraca `HTTP 200`:
  ```bash
  systemctl list-timers firefly-cron.timer
  sudo systemctl start firefly-cron.service
  journalctl -u firefly-cron.service -n 20 --no-pager
  ```
- [ ] Test E2E na `S22+` po uzupełnieniu klucza Gemini i PAT Firefly:
  - 1 paragon solo (zdjęcie przez kafelek **HTTP Shortcuts** → powiadomienie **ntfy** → 1-klik **Zatwierdź** → *Withdrawal* + załącznik JPEG w Firefly III),
  - 1 paragon wspólny (korekta/podział kafelkami w mini-UI → *Withdrawal* + *Transfer → Należności (Settle Up)* + kopia podsumowania).
- [ ] Zweryfikowano wdrożenie i testy E2E na gałęzi `main` (dane testowe wyczyszczone przed startem `2027-01-01`).

## 5. Konfiguracja Dzień 1 (po wdrożeniu)

1. Otwórz `https://budget.home.konzi.dev`, utwórz konto główne, zapisz je w Bitwardenie (`Firefly III (g580)`) i skonfiguruj 6 kont zasobów, 5 źródeł przychodów, 14 kategorii i 8 Bills (bez **Recurring Transactions**) zgodnie z `~/life/budget/START-2027.md`.
2. W **Opcje → Profil → OAuth / Dostęp zdalny** utwórz dwa osobne tokeny **Personal Access Token**:
   - jeden dla **Waterfly III** na `S22+` (nasłuch **Notification Listener** wyłącznie dla **PeoPay**, bez **Portfela Google** — tryb do praktycznej oceny po starcie),
   - drugi jako `firefly_receipts_firefly_token` w `g580.sops.yml` (oraz w Bitwardenie).
3. Po dopisaniu `firefly_receipts_gemini_api_key`, `firefly_receipts_firefly_token` i `firefly_receipts_participants` w `g580.sops.yml` uruchom ponownie `ansible-playbook playbooks/site.yml --tags firefly -K`.
4. Na `S22+` skonfiguruj 1-klikowy kafelek **HTTP Shortcuts**:
   - metoda `POST`, URL `https://receipts.home.konzi.dev/api/receipts`,
   - nagłówek `Authorization: Bearer <FIREFLY_RECEIPTS_API_TOKEN>`,
   - ciało `multipart/form-data`, pole `file` podpięte pod natychmiastowe zdjęcie z aparatu (bez zapisywania w galerii).

## 6. Rollback i Disaster Recovery

- **Szybkie cofnięcie:** zatrzymaj stos (`cd /srv/stacks/firefly && docker compose down`), wyłącz timer (`sudo systemctl disable --now firefly-cron.timer`) i ustaw `firefly_enabled: false` w `vars.yml`.
- **Odtworzenie po awarii:** sekrety z Bitwardena (`Firefly III Stack Secrets (g580)`) / `g580.sops.yml`; baza Firefly III z `/srv/backups/postgres/firefly.sql`, załączniki z `/srv/stacks/firefly/upload`, a baza paragonów Warstwy 2 z `/srv/backups/postgres/firefly-receipts.sql` (wszystkie w backupie **Restic**).
