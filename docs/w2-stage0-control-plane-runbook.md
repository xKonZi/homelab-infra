# Runbook Etapu 0 — Centralne REST API (`api.home.konzi.dev`) i Dashboard (`pulse.home.konzi.dev`)

Instrukcja wdrożenia i weryfikacji **Etapu 0** na **Lenovo G580** (`g580`) — 0-tokenowego REST API sterowania (`homelab-api`) oraz ekranu startowego **Homepage** (`KonZi Pulse`) za **Caddy** wyłącznie po **Tailscale** (**Tier 1**, ADR-012).

---

## 1. Architektura i bezpieczeństwo

- **`homelab-api.service`** (`api.home.konzi.dev`): lekki serwis hostowy w czystym Pythonie (`~15 MB` RAM) działający jako izolowany użytkownik systemowy `homelab-api` w sandboxie `systemd` (`ProtectSystem=strict`, `ProtectHome=true`, `MemoryMax=64M`). Nasłuchuje wyłącznie na gnieździe Unix `/run/homelab-api/api.sock` (brak otwartych portów TCP na hoście).
- **Wewnętrzny most Caddy (`http://caddy:8081`):** dostępny wyłącznie wewnątrz zamkniętej sieci Docker `proxy` (bez publikacji portu na hoście), dzięki czemu kontener **Homepage** odpytuje `homelab-api` z pominięciem pętli TLS i bez dziur w zaporze UFW.
- **`homepage`** (`pulse.home.konzi.dev`): kontener `ghcr.io/gethomepage/homepage:v2.10.0` (`user: 1000:1000`, `read_only: true`, `cap_drop: ALL`, `mem_limit: 256m`, **bez** `docker.sock`), konfiguracja YAML montowana wyłącznie do odczytu (`./config:/app/config:ro`), z trybem dzień/noc (**dzień:** zielona tapeta **Firewatch**, **noc:** animowane tło SVG **Lookout Twilight** + ciemne leśne karty z bursztynowym obramowaniem; przełącznik w prawym dolnym rogu stopki).
- **Lustro healthchecka (`/var/lib/homelab-health/latest.json`):** `homelab-healthcheck` zapisuje atomową kopię raportu (prawa `0640`, bez sekretów), dzięki czemu `homelab-api` pokazuje wynik ostatniego backupu `Restic` i tryb `antigravity-hub.service` bez dostępu do `/home/konzi`.
- **Lustro telemetrii tokenów (`/var/lib/homelab-health/tokens.json`):** hook `Stop` (`token_mirror.py` z `konzi-core`) oraz cykliczny timer `konzi-token-telemetry.timer` (co `615s`, `--with-quota`) zapisują atomową kopię metryk (prawa `0640 konzi:homelab-api`). Endpoint `GET /v1/tokens` (chroniony Bearer tokenem, bez zmian w `ProtectHome=true`) zwraca wyłącznie spłaszczone podsumowania `5h`/`24h`/`7d` i `quota` — **nie ujawnia** `windows.*.top_conversations` ani fragmentów promptów użytkownika.
- **Antigravity CLI (`agy`):** instalowane deklaratywnie przez rolę `agent_host` jako surowa binarka w `~/.local/libexec/agy-cli/agy` oraz izolowany wrapper `~/.local/bin/agy`. Wrapper ustawia osobny `HOME`, `ANTIGRAVITY_GEMINI_DIR` i katalogi `XDG_*` pod `~/.local/state/agy-cli-home`, odpina `DBUS_SESSION_BUS_ADDRESS`, wyłącza auto-updater (`AGY_CLI_DISABLE_AUTO_UPDATE=1`) oraz wymusza zapis tokena do pliku (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`). Zapobiega to kolizji z sesją `antigravity-hub.service` (`~/.gemini/`), która na bezgłowym serwerze powodowała wylogowanie daemona po odświeżeniu tokena OAuth przez CLI.

---

## 2. Wymagane sekrety (`SOPS` w `~/ops` + Bitwarden `02-Infra-Dev-API`)

Przed wdrożeniem z **Arch PC** dopisz 3 sekrety do `~/ops/secops/homelab/g580.sops.yml` (zgodnie z [ansible/inventory/group_vars/all/secrets.yml.example](../ansible/inventory/group_vars/all/secrets.yml.example)) i zapisz ich kopię w **Bitwardenie** (folder `02-Infra-Dev-API`):

1. **`homelab_api_token`** — losowy token **Bearer** (wygenerowany np. `openssl rand -hex 32`), używany przez `WebHookDeck` / `HTTP Shortcuts` i kontener `Homepage`.
2. **`homelab_api_arch_pc_mac`** — adres MAC karty Ethernet **Arch PC** (przeniesiony z ręcznego skryptu `~/.local/bin/wake-arch-pc` do deklaratywnego `SOPS`).
3. **`homepage_vikunja_api_token`** — osobny, wąski token API w **Vikunji** (`https://tasks.home.konzi.dev` → Ustawienia → Tokeny API) z uprawnieniami wyłącznie do odczytu **projektów i zadań** (`projects: read_all` + `tasks: read_all`).
   - *Uwaga:* istniejący token `radicale_vikunja_api_token` ma celowo wyłącznie `tasks: read_all`, a natywny widget `Homepage` odpytuje zarówno zadania, jak i projekty — stąd osobny token.

---

## 3. Wdrożenie z Arch PC (Ansible)

1. Zwaliduj rolę i playbook:
   ```bash
   cd ~/projects/homelab-infra/ansible
   ansible-lint --offline --profile production
   ```
2. Wdróż zmiany dla ról Etapu 0 (oraz odświeżenia lustra healthchecka):
   ```bash
   ansible-playbook playbooks/site.yml --tags agent_host,homelab_api,caddy,homepage --diff -K
   ```
3. Uruchom ten sam przebieg drugi raz, aby potwierdzić pełną idempotencję (`changed=0`, `failed=0`).
4. Odśwież jednorazowo healthcheck na `g580`, aby od razu utworzyć `/var/lib/homelab-health/latest.json`:
   ```bash
   ssh g580 '~/.local/bin/homelab-healthcheck'
   ```

---

## 4. Weryfikacja na żywo

1. **Test endpointu bez auth i z auth (z Arch PC po Tailscale):**
   ```bash
   curl -fsS https://api.home.konzi.dev/v1/health
   curl -s -o /dev/null -w "%{http_code}\n" https://api.home.konzi.dev/v1/host/status   # oczekiwane: 401
   curl -fsS -H "Authorization: Bearer <HOMELAB_API_TOKEN>" https://api.home.konzi.dev/v1/devices | python3 -m json.tool
   curl -fsS -H "Authorization: Bearer <HOMELAB_API_TOKEN>" "https://api.home.konzi.dev/v1/host/status?format=text"
   curl -s -o /dev/null -w "%{http_code}\n" https://api.home.konzi.dev/v1/tokens        # oczekiwane: 401
   curl -fsS -H "Authorization: Bearer <HOMELAB_API_TOKEN>" https://api.home.konzi.dev/v1/tokens | python3 -m json.tool
   curl -fsS -H "Authorization: Bearer <HOMELAB_API_TOKEN>" "https://api.home.konzi.dev/v1/tokens?format=text"
   ```
   Po pierwszym wdrożeniu `agy` CLI sprawdź logowanie i odczyt quoty na `g580`:
   ```bash
   ssh g580 '~/.local/bin/agy login --status || ~/.local/bin/agy login --no-browser'
   ssh g580 '~/.local/bin/agy usage --json && systemctl --user status konzi-token-telemetry.timer --no-pager'
   ```
   - *Uwaga dla bezgłowego Ubuntu Server (`agy 1.6.1+`):* wrapper `~/.local/bin/agy` utrzymuje cały stan CLI w izolowanym `~/.local/state/agy-cli-home/.gemini/antigravity-cli/` (zero styku z `~/.gemini/` używanym przez `antigravity-hub.service`) i automatycznie tworzy względny symlink `antigravity-oauth-token -> antigravity-oauth-token-unified`, gdy po `agy login --no-browser` brakuje jeszcze pliku bez przyrostka `-unified`. Po przejściu na wrapper starego katalogu `~/.gemini/antigravity-cli/` można bezpiecznie usunąć ręcznie po potwierdzeniu, że `agy usage --json` działa.
2. **Test wizualnego dashboardu:** otwórz `https://pulse.home.konzi.dev` na **Galaxy Tab S10 Lite (DeX)** i **Arch PC** — sprawdź kontrolkę **Arch PC**, dane **g580**, licznik urządzeń **Tailscale**, kartę **Antigravity** (grupa **AI**: `5h`, `24h`, `Cache 7d`, `Quota`), kontrolki dostępności usług, natywny widget **Vikunji** oraz przełącznik dzień/noc w prawym dolnym rogu stopki (tryb nocny: animowane **Lookout Twilight**, tryb dzienny: **Firewatch**).
3. **Test wybudzania WoL (ze stanu `poweroff` na Arch PC):**
   ```bash
   curl -fsS -X POST -H "Authorization: Bearer <HOMELAB_API_TOKEN>" "https://api.home.konzi.dev/v1/arch-pc/wake?format=text"
   ```
   Oczekiwane zachowanie: natychmiastowa odpowiedź `202` (`Wysłano WoL do Arch PC`), a po pojawieniu się węzła w Tailscale jedno powiadomienie push przez **ntfy** (`Arch PC online`).

---

## 5. Konfiguracja kafelków mobilnych (`WebHookDeck` i `HTTP Shortcuts`)

### A. `WebHookDeck` (**Galaxy Watch 4 Classic** + **Galaxy S22+**) — test poligonowy

Utwórz na telefonie i zsynchronizuj na zegarek (jako **Tile**):
- **Akcja:** `Obudź Arch PC`
- **Metoda i URL:** `POST https://api.home.konzi.dev/v1/arch-pc/wake?format=text`
- **Nagłówek:** `Authorization: Bearer <HOMELAB_API_TOKEN>`
- **Po wdrożeniu sprawdź:** czy kafelek na **Watch 4 Classic (Bluetooth)** wybudza **Arch PC** przez tunel **Tailscale** na **S22+** (lub czy ruch omija VPN telefonu).

### B. `HTTP Shortcuts` (FOSS zapas pod **Galaxy Tab S10 Lite** / **S22+**)

1. **Kafelek `Obudź Arch PC` (tryb z oczekiwaniem w oknie odpowiedzi):**
   - `POST https://api.home.konzi.dev/v1/arch-pc/wake?wait=true&format=text`
   - Nagłówek: `Authorization: Bearer <HOMELAB_API_TOKEN>`
   - Timeout żądania: `45` s (zwraca np. `Arch PC online (17 s)`).
2. **Kafelek `Kto jest online?`:**
   - `GET https://api.home.konzi.dev/v1/devices?format=text`
   - Nagłówek: `Authorization: Bearer <HOMELAB_API_TOKEN>`
