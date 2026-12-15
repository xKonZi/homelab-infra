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

## 4. Konfiguracja docelowa po wywiadzie Sub15 (`https://tasks.home.konzi.dev`)

Pełny blueprint ergonomii i podziału ról między `Vikunję` a `Radicale` znajduje się w [docs/w2-sub15-ergonomics.md](./w2-sub15-ergonomics.md). Poniżej skrót aktualnej struktury w `Vikunji`:

1. **Klient mobilny na `Galaxy S22+`:** natywna aplikacja **Vicu** (offline-first, widgety, lokalne przypomnienia, bateria w One UI ustawiona na **Nieograniczone**), zastępująca PWA w Firefoksie na telefonie (przeglądarkowe WWW zostaje na **Arch PC** / **Tab S10 Lite**).
2. **3 płaskie projekty** (w polskim interfejsie domyślny projekt `Inbox` o ID `1` wyświetla się na pasku bocznym jako `Własna lista` — nie twórz duplikatu):
   - `Inbox` (`id: 1`, domyślny projekt w ustawieniach ogólnych)
   - `Osobiste` (`id: 2`)
   - `Studia` (`id: 3`, zmiana nazwy z dawnego `Praca i Studia`)
   - *(dawny projekt `Dom i Zakupy` o `id: 4` został wycofany — zakupy i przepisy trafią do przyszłej dedykowanej usługi kuchennej)*
3. **3 etykiety** (pisownia małymi literami, bez etykiet energii i bez sztucznych statusów):
   - `deadline` — nieprzekraczalne terminy (studia, czesne, rachunki), zawsze z prawdziwą datą końcową
   - `obietnica` — bezterminowe zobowiązania wobec ludzi z notatką słów w opisie
   - `czekam` — sprawy w zawieszeniu po cudzej stronie (w opisie data wysłania)
4. **6 Zapisanych Filtrów** (w polskim interfejsie: **Nowy Filtr Stały** pod projektami):
   - `Deadliny`: `done = false && labels in deadline` (`filter_include_nulls: false`)
   - `Następne 7 dni`: `done = false && dueDate <= now+7d` (`filter_include_nulls: false`)
   - `Następne 30 dni`: `done = false && dueDate <= now+30d` (`filter_include_nulls: false`)
   - `Obietnice`: `done = false && labels in obietnica`
   - `Czekam`: `done = false && labels in czekam`
   - `Ogony`: `done = false && project = Osobiste && labels not in deadline && labels not in obietnica && labels not in czekam` (włączyć opcję uwzględniania zadań bez ustawionej wartości — `filter_include_nulls: true`, aby zadania bez etykiet nie znikały; zweryfikować w UI `2.8.0`)
5. **Zadania cykliczne i przykładowe na start:** `Czesne na studiach` (`Studia`, `deadline`, co miesiąc), `Rachunki za mieszkanie` (`Osobiste`, `deadline`, co miesiąc) oraz pierwsze zadanie porządkowe, np. `Zamknąć nieużywane konto bankowe` w projekcie `Osobiste`.

---

## 5. Presety `HTTP Shortcuts` (archiwum — odcięte od zadań 2026-12-15)

Decyzją z `2026-12-15` aplikacja **HTTP Shortcuts** została całkowicie odcięta od `Vikunji` i zadań (czysty rozdział ekosystemów: `HTTP Shortcuts` zostaje wyłącznie pod przyszłe sterowanie homelabem, a zadania obsługuje natywne **Vicu**). Poniższa sekcja pozostaje wyłącznie jako archiwalna dokumentacja zweryfikowanej składni API `Vikunji 2.8.0`.

Wąski token API (**Ustawienia → Tokeny API**) używany przez `HTTP Shortcuts`:
- `projects`: `read_all`, `read_one`
- `tasks`: `create`, `read_all`, `read_one`
- `labels`: `read_all`
- `tasks_labels`: `create`, `read_all` *(osobna sekcja od `labels` — wymagana do przypinania etykiet przez API)*

W aplikacji **HTTP Shortcuts** konfiguruje się **zmienne globalne** (w treści JSON wstawiane przyciskiem `{ }`):
- `vikunja_token` — typ **Stała** (wartość tokenu API)
- `task_title` — typ **Tekst** z włączoną opcją **Koduj jako JSON** (*JSON Encode*, chroni przed cudzysłowami w nazwie zadania)
- `due_tomorrow` — typ **Stała** z pustą wartością początkową (wyliczana automatycznie przed wysłaniem wariantu z terminem)

Każdy kafelek wykonuje żądanie `PUT` na:
- URL: `https://tasks.home.konzi.dev/api/v1/projects/{PROJECT_ID}/tasks`
- Nagłówki:
  - `Authorization: Bearer {vikunja_token}`
- Treść żądania: **Własny tekst** (`application/json`)
- Obsługa odpowiedzi: **Prawidłowa odpowiedź** → *Pokaż niestandardowy komunikat* w trybie *Powiadomienie* (Toast), **Błąd odpowiedzi** → *Pokaż szczegółowy komunikat o błędzie*.

Zweryfikowane szablony żądań **API**:

| Kafelek | Docelowy projekt | Treść żądania JSON |
| :--- | :--- | :--- |
| **`+ Inbox`** | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}"}` |
| **`+ Pilne <48h`** *(opcjonalny wzorzec z terminem)* | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}", "priority": 4, "due_date": "{due_tomorrow}"}` |
| **`+ Z etykietą`** *(opcjonalny wzorzec dwuetapowy)* | `Inbox` (`projects/1/tasks`) | `{"title": "{task_title}"}` + skrypt przypinający `label_id` |

### Skrypty JS dla terminu i przypięcia etykiety

- **Wyliczanie `due_date` (`Skrypty → Uruchom przed wykonaniem`):** w API Vikunji `2.8.0` pole terminu to `due_date` (w formacie `YYYY-MM-DDTHH:mm:ssZ`):
  ```javascript
  const d = new Date();
  d.setDate(d.getDate() + 1);
  d.setHours(20, 0, 0, 0);
  setVariable('due_tomorrow', d.toISOString().replace(/\.\d{3}Z$/, 'Z'));
  ```
- **Przypięcie etykiety po utworzeniu (`Skrypty → Uruchom w przypadku powodzenia`):** pole `labels` w modelu `models.Task` jest tylko do odczytu przy tworzeniu zadania, więc etykietę (np. `label_id: <ID_ETYKIETY>`) przypina drugi krok po utworzeniu zadania:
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
      body: JSON.stringify({ label_id: 1 })
    }
  );
  if (res.status !== 'success') {
    showToast('Dodano zadanie, ale błąd etykiety: ' + res.status);
  }
  ```

---

## 6. Otwarte po wdrożeniu (dalsze kroki)

Zweryfikowany plan wdrożenia ergonomii znajduje się w [docs/w2-sub15-ergonomics.md](./w2-sub15-ergonomics.md). Pozostałe otwarte tematy:

1. **Osobna sesja „psychologiczna” dla `Vikunja + Vicu`:** ułożenie docelowego modelu codziennego używania od realnych spraw użytkownika (uproszczenie etykiet i przypomnień, konfiguracja ustawień i widgetu **Vicu** na `Galaxy S22+`, weryfikacja baterii `Nieograniczone` — bez `HTTP Shortcuts`, które zostały odcięte od zadań).
2. **0-tokenowy sync `CardDAV → CalDAV` na `g580` (z Arch PC / Ansible):** synchronizacja urodzin i rocznic z `Kontakty` do `Rocznice i Okazje` (wyłącznie wpisy z prefiksem UID; domyślne przypomnienia 7 dni przed o 18:00 + 1 dzień przed o 18:00).
3. **Cotygodniowy 0-tokenowy Radar Vikunji (po ułożeniu i 1–2 tygodniach używania `Vicu`):** podpięcie wąskiego tokenu **tylko do odczytu** pod raport `/reflect` (stan `Inbox`, sprawy `czekam` >14 dni, „ogony” >30 dni, nadchodzące `Deadliny` 14 dni) bez utrzymywania osobnych skryptów ręcznych typu `Co teraz?`.
