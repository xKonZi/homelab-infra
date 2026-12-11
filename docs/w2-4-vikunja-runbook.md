# Runbook Fazy W2.4 — Vikunja + PostgreSQL 17 i workflow Sub15

Instrukcja wdrożenia, weryfikacji i wstępnej konfiguracji **Vikunji (`2.8.0`)** z dedykowanym kontenerem **PostgreSQL (`17.12-alpine`)** na serwerze domowym **Lenovo G580** (`g580`) pod adresem `https://tasks.home.konzi.dev` (wyłącznie po Tailscale — Tier 1, ADR-012).

---

## 1. Architektura i zasady bezpieczeństwa (W2.4)

- **Model 1 Sub15:**
  - `Vikunja` obsługuje wyłącznie zadania, listy, projekty i terminy (`VIKUNJA_SERVICE_ENABLECALDAV=false`).
  - `Radicale` obsługuje wyłącznie przyklepany czas i kontakty.
  - `VIKUNJA_SERVICE_ENABLEREGISTRATION=false` — start solo (**Pilot 1**), konta tworzone wyłącznie ręcznie przez CLI po wdrożeniu.
  - `VIKUNJA_MAILER_ENABLED=false` i `VIKUNJA_SERVICE_ENABLEEMAILREMINDERS=false` — na start czysty model *pull* (zero SMTP i zero powiadomień push).
- **Hardening i izolacja sieciowa:**
  - `vikunja` (`user: 1000:1000`, `read_only: true`, `cap_drop: ALL`, `no-new-privileges`, `init: true`, `mem_limit: 256m`) w sieciach `proxy` (Caddy) i `vikunja_internal`.
  - `vikunja-db` (`postgres:17.12-alpine`, `user: 70:70`, `read_only: true` + `tmpfs` `/run/postgresql` i `/tmp`, `cap_drop: ALL`, `no-new-privileges`, `init: true`, `mem_limit: 256m`, `shm_size: 128m`) wyłącznie w odizolowanej sieci wewnętrznej `vikunja_internal` (brak dostępu z `proxy` ani z hosta).
- **Backup bazy PostgreSQL przed Restic (`03:30`):**
  - Surowy katalog `/srv/stacks/*/pgdata` jest wykluczony z backupu Restic.
  - Główny skrypt `/usr/local/sbin/homelab-backup` przed uruchomieniem Restic wykonuje po kolei skrypty z katalogu `/etc/restic/pre-backup.d/`.
  - Hak `10-vikunja-pg-dump.sh` wykonuje atomowy, nieskompresowany zrzut SQL (`pg_dump --format=plain --clean --if-exists --no-owner --no-privileges`) do `/srv/backups/postgres/vikunja.sql` (`0600`).
  - Błąd pojedynczego haka **nie blokuje** zrzutu innych baz ani głównego backupu Restic (wczorajszy spójny zrzut SQL, `Radicale`, `/etc` i `/home/konzi` nadal trafiają na Google Drive), ale wysyła pilny alert na `ntfy` i zwraca kod błędu `1`.

---

## 2. Wdrożenie z Arch PC (po scaleniu W2.3 `feat/w2-radicale` do `main`)

1. Przełącz gałąź roboczą:
   ```bash
   cd ~/projects/homelab-infra
   git fetch --all
   git checkout feat/w2-vikunja
   ```
2. Wygeneruj dwa losowe sekrety hex (32 bajty = 64 znaki) na Arch PC i zapisz je w Bitwardenie (zanim trafią do SOPS):
   ```bash
   openssl rand -hex 32
   openssl rand -hex 32
   ```
3. Zaszyfruj oba sekrety w prywatnym repozytorium `~/ops/secops/homelab/g580.sops.yml`:
   ```bash
   sops ~/ops/secops/homelab/g580.sops.yml
   ```
   Dopisz klucze zgodne z `ansible/inventory/group_vars/all/secrets.yml.example`:
   ```yaml
   vikunja_db_password: "<WYGENEROWANY_HEX_1>"
   vikunja_service_secret: "<WYGENEROWANY_HEX_2>"
   ```
4. Uruchom lint, dry-run i właściwe wdrożenie Ansible z katalogu `ansible/`:
   ```bash
   cd ~/projects/homelab-infra/ansible
   ansible-lint --offline --profile production
   ansible-playbook playbooks/site.yml --check --diff -K
   ansible-playbook playbooks/site.yml -K
   ```

---

## 3. Testy odbiorcze na `g580` i utworzenie konta (Pilot 1)

1. Sprawdź status i healthchecki kontenerów oraz brak portu/sieci `proxy` na bazie:
   ```bash
   docker ps --filter "name=vikunja"
   docker inspect -f '{{.Name}} -> {{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' vikunja vikunja-db
   ```
   Oczekiwane: `vikunja` i `vikunja-db` w stanie `healthy`; `vikunja-db` podpięte wyłącznie do `vikunja_vikunja_internal`.
2. Sprawdź odpowiedź HTTPS po Tailscale przez Caddy (metoda `GET` — endpoint `/api/v1/info` zwraca `405` dla `HEAD`):
   ```bash
   curl -fsSL https://tasks.home.konzi.dev/api/v1/info | python3 -m json.tool
   ```
   Oczekiwane: kod `200`, `version: "v2.8.0"`, `registration_enabled: false`, `caldav_enabled: false`, `email_reminders_enabled: false`.
3. Utwórz ręcznie pierwsze konto użytkownika (`konzi`) przez CLI (rejestracja publiczna jest wyłączona) i zapisz dane logowania w Bitwardenie:
   ```bash
   docker exec -it vikunja /app/vikunja/vikunja user create --username konzi --email <TWÓJ_EMAIL>
   ```
4. Przetestuj ręcznie hak zrzutu PostgreSQL i uprawnienia pliku wynikowego:
   ```bash
   sudo /etc/restic/pre-backup.d/10-vikunja-pg-dump.sh
   sudo ls -lh /srv/backups/postgres/vikunja.sql
   sudo head -n 15 /srv/backups/postgres/vikunja.sql
   ```
   Oczekiwane: kod wyjścia `0`, uprawnienia `-rw-------` (`0600`), niepusty zrzut PostgreSQL z nagłówkiem `pg_dump`.

---

## 4. Konfiguracja bazowa w PWA (`https://tasks.home.konzi.dev`)

1. Zainstaluj **Vikunja** jako PWA w przeglądarce na **Galaxy S22+** (i opcjonalnie **Tab S10 Lite** / **Arch PC**), aby przetestować wbudowane **Quick Add Magic**.
2. Utwórz **4 płaskie projekty** (w polskim interfejsie domyślny projekt `Inbox` o ID `1` wyświetla się na pasku bocznym jako `Własna lista` — nie twórz duplikatu):
   - `Inbox` (`id: 1`, domyślny projekt w ustawieniach ogólnych)
   - `Osobiste` (`id: 2`)
   - `Praca i Studia` (`id: 3`)
   - `Dom i Zakupy` (`id: 4`, przygotowany pod współdzielenie z lokatorem w Pilocie 2)
3. Utwórz **2 bazowe etykiety** (pisownia małymi literami, używana bezpośrednio w filtrach):
   - `w-toku` (`id: 1` — pilnuje limitu maks. 3 zadań w toku)
   - `szybkie` (`id: 2` — zadania poniżej 15 min)
4. Utwórz **3 Zapisane Filtry** (w polskim interfejsie: **Nowy Filtr Stały** pod projektami):
   - `Pilne (<48h)`: `done = false && dueDate <= now+48h` — **odznacz** opcję uwzględniania zadań bez ustawionej wartości (`filter_include_nulls: false`), aby zadania bez terminu nie wpadały do pilnych
   - `W toku (max 3)`: `done = false && labels in w-toku`
   - `Szybkie (<15 min)`: `done = false && labels in szybkie`
5. Dodaj pierwsze realne zadanie z inboxa: **`Zamknąć konto w mBanku`** (projekt `Osobiste`).

---

## 5. Presety Sub15 w `HTTP Shortcuts` (F-Droid na Galaxy S22+)

Po zalogowaniu się w PWA wygeneruj w ustawieniach konta wąski token API (**Ustawienia → Tokeny API**):
- `projects`: `read_all`, `read_one`
- `tasks`: `create`, `read_all`, `read_one`
- `labels`: `read_all`
- `tasks_labels`: `create`, `read_all` *(osobna sekcja od `labels` — wymagana do przypinania etykiet przez API)*

W aplikacji **HTTP Shortcuts** utwórz **3 zmienne globalne** (w treści JSON zmienne wstawiaj przyciskiem `{ }`, aby aplikacja poprawnie je powiązała):
- `vikunja_token` — typ **Stała** (wartość tokenu API)
- `task_title` — typ **Tekst** z włączoną opcją **Koduj jako JSON** (*JSON Encode*, chroni przed cudzysłowami w nazwie zadania)
- `due_tomorrow` — typ **Stała** z pustą wartością początkową (wyliczana automatycznie przed wysłaniem presetu `+ Pilne <48h`)

Każdy kafelek na ekranie głównym wykonuje żądanie `PUT` na:
- URL: `https://tasks.home.konzi.dev/api/v1/projects/{PROJECT_ID}/tasks`
- Nagłówki:
  - `Authorization: Bearer {vikunja_token}`
- Treść żądania: **Własny tekst** (`application/json`)
- Obsługa odpowiedzi: **Prawidłowa odpowiedź** → *Pokaż niestandardowy komunikat* w trybie *Powiadomienie* (Toast), **Błąd odpowiedzi** → *Pokaż szczegółowy komunikat o błędzie*.

Zweryfikowane **4 presety**:

| Kafelek | Docelowy projekt | Treść żądania JSON |
| :--- | :--- | :--- |
| **`+ Inbox`** | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}"}` |
| **`+ Pilne <48h`** | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}", "priority": 4, "due_date": "{due_tomorrow}"}` |
| **`+ Szybkie`** | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}"}` |
| **`+ Zakupy`** | `Dom i Zakupy` (`projects/4/tasks`) | `{"title": "{task_title}"}` |

### Skrypty JS dla `+ Pilne <48h` i `+ Szybkie`

- **`+ Pilne <48h` (`Skrypty → Uruchom przed wykonaniem`):** w API Vikunji `2.8.0` pole terminu to `due_date` (w formacie `YYYY-MM-DDTHH:mm:ssZ`):
  ```javascript
  const d = new Date();
  d.setDate(d.getDate() + 1);
  d.setHours(20, 0, 0, 0);
  setVariable('due_tomorrow', d.toISOString().replace(/\.\d{3}Z$/, 'Z'));
  ```
- **`+ Szybkie` (`Skrypty → Uruchom w przypadku powodzenia`):** pole `labels` w modelu `models.Task` jest tylko do odczytu przy tworzeniu zadania, więc etykietę `szybkie` (`label_id: 2`) przypina drugi krok po utworzeniu zadania:
  ```javascript
  const task = JSON.parse(response.body);
  const token = getVariable('vikunja_token');
  const res = sendHttpRequest(
    'https://tasks.home.konzi.dev/api/v1/tasks/' + task.id + '/labels',
    {
      method: 'PUT',
      headers: {
        'Authorization': 'Bearer ' + token,
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({ label_id: 2 })
    }
  );
  if (res.status !== 'success') {
    showToast('Dodano zadanie, ale błąd etykiety: ' + res.status);
  }
  ```

---

## 6. Otwarte po wdrożeniu (świadomie odłożone)

1. **Osobne psychologiczne `/grill-me` dla etykiet kontekstowych / energetycznych:** w W2.4 świadomie pominięto cudze etykiety energii — wracamy do projektu własnych etykiet dopasowanych stricte pod Twój rytm pracy po kilku dniach testów PWA i presetów.
2. **Rozwiązanie twardych terminów dalekich (np. „praca na studia za 2 tygodnie”):** po kilku dniach używania (razem z budową 0-tokenowego skryptu `Co teraz?` w Pythonie) rozstrzygniemy wybór między:
   - warunkowym 1-razowym digestem z API Vikunji na temat `reminders` w `ntfy` (np. próg 7 dni i 48 h przed twardym terminem), a
   - wpisywaniem wyłącznie twardych całodniowych kamieni milowych do kalendarza w `Radicale`.
