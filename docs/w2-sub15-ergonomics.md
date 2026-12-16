# Blueprint ergonomii Sub15 — Radicale (CalDAV/CardDAV) i Vikunja

- **Warstwa / Repo:** `homelab-infra` (`W2.3` + `W2.4`)
- **Host / Zakres:** `g580` (`cal.home.konzi.dev`, `tasks.home.konzi.dev`) + `Galaxy S22+` (`Vicu`, `DAVx5`, Kalendarz/Kontakty)
- **Autorstwo:** Koncepcja, scenariusze i weryfikacja: **KonZi** | Dokumentacja i współprojektowanie: **Antigravity**

---

## 1. Cel i złota granica podziału (Model 1 Sub15)

System powstał bezpośrednio pod realne codzienne scenariusze użytkownika bez narzucania ogólnych metodologii produktywności. Podstawowa reguła: **zero dublowania między narzędziami** i tarcie poniżej 15 sekund (**Sub15**) na urządzeniach mobilnych.

```mermaid
flowchart LR
    In["Sytuacja lub myśl z życia"] --> Q1{"Ma konkretną godzinę lub dzień?"}
    Q1 -->|Tak| Cal["Radicale (CalDAV): praca, zajęcia, egzaminy, spotkania, obietnice na godzinę, święta, rocznice"]
    Q1 -->|Nie| Q2{"Zakupy, przepisy, finanse lub IT?"}
    Q2 -->|"IT / serwer / workflow"| BD["konzi-core (/brain-dump)"]
    Q2 -->|"Zakupy i przepisy"| Kit["Osobna usługa kuchenna (kierunek Mealie)"]
    Q2 -->|"Cele finansowe"| Bud["Osobna aplikacja budżetowa"]
    Q2 -->|"Zadanie, deadline, obietnica, ogon"| Vik["Vikunja (Vicu na Androidzie)"]
```

### Podział odpowiedzialności

- **`Radicale` (Kalendarz i Kontakty):** wszystko, co wycina twardy czas z doby albo wiąże się z konkretną godziną czy datą w kalendarzu (blok pracy, plan zajęć na semestr, egzaminy, spotkania, obietnice o konkretnej godzinie, dni ustawowo wolne, rocznice/okazje oraz urodziny w `CardDAV`).
- **`Vikunja` (Zadania):** deadliny z notatkami wymagań w opisie Markdown, cykliczne opłaty (np. czesne, rachunki), bezterminowe obietnice, gołe „ogony” bez presji czasu (np. zamknięcie nieużywanego konta bankowego, wizyta u lekarza, sprawy urzędowe/mailowe), sprawy w zawieszeniu po cudzej stronie oraz szybkie wrzutki życiowe.
- **Poza zakresem `Vikunji` i `Radicale`:**
  - wrzutki techniczne i workflowowe (`/brain-dump` w `konzi-core`),
  - przepisy i automatyczna lista zakupów (przyszła dedykowana usługa kuchenna, np. `Mealie` — rezygnacja z ręcznego dopisywania pojedynczych produktów w `Vikunji`),
  - cele finansowe (osobna aplikacja budżetowa).

---

## 2. Architektura `Vikunji` (odchudzona po wdrożeniu W2.4)

> [!NOTE]
> **Status na 2026-12-15:** Przebudowa struktury w `Vikunji` (3 projekty, 3 etykiety, 6 filtrów z działającym `Ogony`, 2 cykliczne opłaty + 1 ogon) oraz instalacja **Vicu** na `Galaxy S22+` zostały wykonane technicznie. `HTTP Shortcuts` zostało jednak całkowicie odcięte od zadań (rozdział ekosystemów: sterowanie homelabem osobno, zarządzanie czasem osobno), a docelowy model codziennego używania **Vikunja + Vicu** (uproszczenie etykiet/przypomnień oraz konfiguracja samej aplikacji **Vicu**) został świadomie odłożony na osobną sesję zaczynającą od realnych spraw użytkownika.

### Klient mobilny i cięcie tarcia na Androidzie

- **Klient główny na `Galaxy S22+`:** natywna aplikacja **Vicu** (Kotlin / Jetpack Compose / Material 3, tryb *offline-first*, natywne widgety, lokalne przypomnienia). Jednorazowo w One UI należy ustawić oszczędzanie baterii dla **Vicu** na **Nieograniczone**, aby lokalne powiadomienia o terminach nie przychodziły z opóźnieniem.
- **Co usuwamy z telefonu:**
  - PWA `Vikunji` w Firefoksie (brak trybu offline i zbędne tarcie przy codziennym odhaczaniu),
  - kafelek `+ Zakupy` w `HTTP Shortcuts`,
  - pomysł osobnego kafelka `Co teraz?` w `Termux:Widget` (zastępuje go natywny widget **Vicu**).
- **Los pozostałych kafelków `HTTP Shortcuts`:** decyzją z `2026-12-15` wszystkie kafelki `HTTP Shortcuts` zostały całkowicie odcięte od `Vikunji` i zadań — aplikacja zostaje wyłącznie pod przyszłe sterowanie homelabem.

### 3 płaskie projekty

| Projekt | Rola | Zasady użycia |
| :--- | :--- | :--- |
| **`Inbox`** *(ID `1`, `Własna lista` w polskim UI)* | Szybkie wrzutki życiowe z głowy (<10 s) | Zero tagów i zero dat przy wrzucaniu; porządkowane raz w tygodniu |
| **`Studia`** *(ID `3`, zmiana nazwy z `Praca i Studia`)* | Prace do oddania, nauka do egzaminów, czesne | Wymagania prowadzącego dopisywane od razu na żywo w opisie Markdown; zawsze z etykietą `deadline` |
| **`Osobiste`** *(ID `2`)* | Rachunki za mieszkanie, obietnice bez godziny, „ogony”, sprawy `czekam`, cele życiowe, drobne prywatne przypominajki pod pracę | Zero danych firmowych/RODO; projekt `Dom i Zakupy` (ID `4`) zostaje usunięty |

### 3 etykiety (i zasada świętej daty)

Zrezygnowano z etykiet energii, kontekstów (`pc`, `na-miescie`) oraz sztucznych statusów (`w-toku`, `szybkie`). Sztuczne daty i etykiety dla spraw bez zewnętrznych konsekwencji nie mają mocy sprawczej i rozmywają prawdziwe terminy — dlatego **data końcowa (`due_date`) w `Vikunji` jest zarezerwowana wyłącznie dla realnych terminów**:

| Etykieta | Znaczenie | Zasady pola daty i opisu |
| :--- | :--- | :--- |
| **`deadline`** | Nieprzekraczalne terminy (zadania na studia, nauka do egzaminu, czesne, rachunki) | Zawsze z prawdziwą datą końcową i przypomnieniem z wyprzedzeniem |
| **`obietnica`** | Zobowiązania bez konkretnej godziny (*„przegadać temat”, „dać znać kiedy jestem wolny”*) | Imię osoby na początku tytułu + dosłowna notatka słów w opisie, aby nie mieć wątpliwości później *(obietnice na konkretną godzinę trafiają wyłącznie do `Radicale`)* |
| **`czekam`** | Sprawy w zawieszeniu po cudzej stronie (wysłany mail, wniosek w urzędzie/banku) | W opisie data wysłania; data przypomnienia ustawiana tylko wtedy, gdy wiadomo kiedy się upomnieć |
| *(brak etykiety)* | „Ogony” bez presji czasu w `Osobiste` (lekarz, bank, maile organizacyjne) | Zero zmyślonych dat; przeglądane podczas krótkiego okna przeglądowego i zasady uczciwego czyszczenia po 30 dniach |

### 6 filtrów stałych (`Vikunja 2.8.0`)

Stare filtry (`Pilne (<48h)`, `W toku (max 3)`, `Szybkie (<15 min)`) zostają usunięte, a w ich miejsce trafia 6 filtrów dopasowanych do realnych scenariuszy (obok wbudowanych w **Vicu** widoków `Inbox`, `Dziś` i `Nadchodzące`):

1. **`Deadliny`**: `done = false && labels in deadline` *(wyłączona opcja `filter_include_nulls`)*
2. **`Następne 7 dni`**: `done = false && dueDate <= now+7d` *(wyłączona opcja `filter_include_nulls`)*
3. **`Następne 30 dni`**: `done = false && dueDate <= now+30d` *(wyłączona opcja `filter_include_nulls`)*
4. **`Obietnice`**: `done = false && labels in obietnica`
5. **`Czekam`**: `done = false && labels in czekam`
6. **`Ogony`**: `done = false && project = Osobiste && labels not in deadline && labels not in obietnica && labels not in czekam`
   - **Uwaga techniczna:** w `Vikunji` wykluczanie etykiet (`not in`) ukrywa zadania bez żadnej etykiety, jeśli nie jest zaznaczona opcja **Uwzględnij zadania bez ustawionej wartości** (`filter_include_nulls: true`). Należy włączyć ją dla filtra `Ogony` i zweryfikować wynik na żywo w UI `2.8.0`.

### Cykliczne opłaty na start (2 zadania)

- **Czesne na studiach** — projekt `Studia`, etykieta `deadline`, powtarzanie co miesiąc + przypomnienie z wyprzedzeniem.
- **Rachunki za mieszkanie** — projekt `Osobiste`, etykieta `deadline`, powtarzanie co miesiąc + przypomnienie z wyprzedzeniem.

---

## 3. Architektura Kalendarza (`Radicale`) i Kontaktów (`CardDAV`)

| Kolekcja w `Radicale` | Zawartość | Status | Przypomnienia i zasady praktyczne |
| :--- | :--- | :--- | :--- |
| **`Osobisty`** *(istnieje)* | Spotkania prywatne, wizyty lekarskie, serwis, obietnice na konkretną godzinę | **Zajęty** | 1 dzień + 1 h przed (lub 30 min przed przy odbiorze/wyjściu) |
| **`Praca`** *(istnieje, dawniej `Praca i Studia`)* | Blok pracy liczony w realnych godzinach bez dojazdów (osobna reguła cykliczna dla krótszego dnia w tygodniu; polskie dni ustawowo wolne 2026–2030 wykluczone przez `EXDATE`) | **Zajęty** | Praca: **brak** *(przy urlopie/L4 kasowane jest wyłącznie pojedyncze wystąpienie)* |
| **`Studia (WSIiZ)`** *(wdrożona, `a2cc0870-ed07-ce73-c846-7b1c90260725`)* | Plan zajęć synchronizowany automatycznie 0-tokenowym timerem `radicale-wsiz-sync` z publikowanego linku ICS Outlooka uczelnianego (`Online (Webex)` oraz sale stacjonarne bez obcinania prefiksu kampusu) **oraz** ręczne wpisy `SPRAWDZIAN` / `EGZAMIN` / `ZALICZENIE` *(feed Outlooka ich nie eksportuje; timer ściśle zachowuje wpisy ręczne bez prefiksu UID i bez `X-KONZI-MANAGED`)*; pełna izolacja od kalendarza `Praca` | **Zajęty** | Zajęcia online: pojedyncze powiadomienie `ACTION:DISPLAY` **15 min przed** (`-PT15M`); zajęcia stacjonarne: **brak**; ręczne `SPRAWDZIAN` / `EGZAMIN` / `ZALICZENIE`: 1 dzień + 1 h przed |
| **`Święta`** *(wdrożona)* | Wyłącznie 14 polskich dni ustawowo wolnych od pracy (w tym wolna Wigilia `24.12`), zaimportowane z czystego pliku ICS na lata **2026–2050** (350 wpisów) | **Wolny** | **Brak** — jednoznaczny sygnał dla przyszłego `free-time-service`, że tego dnia nie obowiązuje blok pracy; w `DAVx5` tryb *tylko do odczytu* |
| **`Rocznice i Okazje`** *(wdrożona)* | Wspólny kalendarz na stałe okazje grupowe (`Dzień Babci 21.01`, `Dzień Dziadka 22.01`, `Walentynki 14.02`, `Dzień Kobiet 08.03`, `Dzień Matki 26.05`, `Dzień Ojca 23.06`, `Mikołajki 06.12`) i inne ręczne rocznice **oraz** automatycznie generowane urodziny i rocznice z kontaktów (`CardDAV → CalDAV`, 0-tokenowy timer `systemd` na `g580` zarządzający wyłącznie własnymi wpisami po prefiksie UID bez ruszania ręcznych okazji). **Założenia presetu ręcznych wpisów:** wpis całodniowy (`VALUE=DATE`), coroczny (`RRULE:FREQ=YEARLY`), status **Wolny** (`TRANSP:TRANSPARENT`), 2 zwykłe powiadomienia `ACTION:DISPLAY` (nie głośne alarmy), ręczne `UID` bez prefiksu `konzi-carddav-sync-` i bez `X-KONZI-MANAGED` | **Wolny** | Domyślne powiadomienia: **7 dni przed o 18:00 (`-P6DT6H`) + 1 dzień przed o 18:00 (`-PT6H`)** (bez powiadomień o 09:00 ze względu na pracę i studia); nigdy nie znosi bloku pracy i nie zaśmieca `Osobistego` |
| **`Kontakty (CardDAV)`** *(istnieje)* | Jedno źródło prawdy (**Radicale + DAVx5** + wbudowane **Kontakty Samsunga** dla pełnej zgodności z dialerem, **Watch 4** i **WhatsAppem**); pola `BDAY` i rocznice zasilą `Rocznice i Okazje` | — | Zweryfikowano na żywo `2026-12-15`: synchronizacja na `g580` działa, ale **Kalendarz Samsunga (One UI)** nie obsługuje warstwy urodzin dla kont `DAVx5` |

### Konwencja bazy kontaktów („prywatny Facebook”)

- **Hybrydowe nazewnictwo pod ekran połączeń:** w polach głównych `Imię / Nazwisko` trafia nazwa, którą chcesz widzieć na ekranie przychodzącego połączenia i na zegarku (np. `Mama` dla bliskiej rodziny albo `Imię Nazwisko`), a pełne imię, nazwisko i dodatkowe informacje lądują w polu `Pseudonim` / `Notatka` (wyszukiwarka nadal je indeksuje).
- **Pole `Organizacja / Stanowisko`:** obowiązkowe przy kontaktach z grup `Praca`, `Studia` i `Usługi` (koniec z gołymi numerami bez kontekstu, np. `Mechanik`, `Mieszkanie — hydraulik`), opcjonalne przy `Family` / `Friends`.
- **5 stałych grup:** `Rodzina`, `Znajomi`, `Studia`, `Praca`, `Usługi` (w `DAVx5` metoda grup ustawiona jako kategorie `CATEGORIES` pojedynczych kontaktów dla czystego syncu między urządzeniami; wbudowane grupy systemowe Samsunga zapisują się w `CATEGORIES` pod kluczami `Family` i `Friends`).
- **Zdjęcia profilowe:** dodawane bezpośrednio przez wbudowany edytor **Kontaktów Samsunga** (automatyczne przycięcie przechodzi czysto przez `DAVx5` do `Radicale`).

---

## 4. Gotowość pod integracje i dalszy rozwój

- **0-tokenowy sync `CardDAV → CalDAV` na `g580` (`radicale-carddav-sync`):** lekki timer `systemd` (`*-*-* 00/2:15:00`) wdrażany przez Ansible w roli `radicale`.
  - **Least-privilege ACL (`from_file` w `/config/rights`):** konto główne `konzi` zachowuje pełne prawa właściciela (`owner_only`), natomiast konto serwisowe `radicale-sync` dostaje wyłącznie `r` na `konzi/kontakty`, `rwdo` na `konzi/07319b40-6cbf-6376-32f5-a33aa6d9232c` (`Rocznice i Okazje`) oraz `rwdo` na `konzi/a2cc0870-ed07-ce73-c846-7b1c90260725` (`Studia (WSIiZ)` — zapis/usuwanie wpisów bez możliwości usunięcia lub nadpisania kolekcji) i brak dostępu do `Święta`, `Osobisty` oraz `Praca`.
  - **Bezpieczeństwo danych i idempotencja:** skrypt (`radicale-carddav-sync.py`, czysta biblioteka standardowa Pythona) odczytuje `BDAY`, `ANNIVERSARY` oraz pary `X-ABDATE` / `X-ABLABEL` przez `REPORT`, wylicza deterministyczny `UID` z prefixem `konzi-carddav-sync-` i modyfikuje/usuwa wyłącznie wpisy posiadające jednocześnie ten prefix **oraz** właściwość `X-KONZI-MANAGED:carddav-sync`. Zapisy używają nagłówków `If-None-Match: *` / `If-Match` (ETag), puste źródło (`0` kontaktów) lub błąd HTTP/XML przerywa pracę *fail-closed* bez usuwania wpisów oraz wysyła alert przez `homelab-notify`, a przypomnienia ustawiane są na `-P6DT6H` i `-PT6H` (**7 dni przed o 18:00 + 1 dzień przed o 18:00**).
- **0-tokenowy sync `WSIiZ Outlook ICS → CalDAV` na `g580` (`radicale-wsiz-sync`):** lekki timer `systemd` (`*-*-* 00/4:30:00`) wdrażany przez Ansible w roli `radicale`.
  - **Formatowanie i strefy czasowe:** skrypt (`radicale-wsiz-sync.py`, czysta biblioteka standardowa Pythona) pobiera tajny link ICS publikowany z uczelnianego Outlook Web (`radicale_wsiz_ics_url` w SOPS), mapuje strefę Microsoftu `Central European Standard Time` przez `zoneinfo` (`Europe/Warsaw`) do jednoznacznego UTC (lub `VTIMEZONE` przy `RRULE`), wyciąga typ i nazwę przedmiotu (`💻 [W] ...` dla zajęć online / `[L] ...` dla stacjonarnych) zachowując oryginalne oznaczenia sal bez obcinania prefiksu kampusu, przenosi klikalny link Webex do `DESCRIPTION` i `URL` (`LOCATION: Online (Webex)`), oraz ustawia pojedyncze powiadomienie `ACTION:DISPLAY` **15 min przed** wyłącznie dla zajęć online (stacjonarne bez alarmu).
  - **Izolacja i redakcja sekretu:** zarządza wyłącznie wpisami posiadającymi jednocześnie prefix `konzi-wsiz-sync-` i właściwość `X-KONZI-MANAGED:wsiz-ics-sync`, stosuje `If-None-Match: *` / `If-Match`, tryb *fail-closed* przy pustym źródle lub błędzie HTTP oraz maskuje sekretny URL feedu (`<WSIZ_ICS_URL>`) w logach i alertach `homelab-notify`.
- **Preferowany kierunek warstwy WRITE / presetów kalendarza *(z możliwością zmiany)*:** rozdział warstwy **READ** (zostaje natywny **Kalendarz Samsunga + DAVx5** dla pełnej zgodności z kafelkiem Agendy i komplikacją na **Galaxy Watch 4 Classic**) od przyszłej warstwy **WRITE** (wspólne mikro-API presetów za `Caddy` po **Tailscale** na `g580` w ramach **Etapu 0** z `homelab-control-plane.md`). Serwer trzyma logikę 3 minimalnych presetów (**Wizyta** w `Osobisty`, **Sprawdzian/Egzamin** w `Studia (WSIiZ)`, **Okazja** w `Rocznice i Okazje`), a klient wysyła tylko 2–3 pola: najpierw 1-ekranowe **PWA** na `S22+`/tablet/PC, a w przyszłości (po resecie/debloacie **Watch 4 Classic** BT-only) opcjonalny front **Wear OS** z obrotowym pierścieniem i cienkim przekaźnikiem przez telefon (BT → Tailscale) oraz opcjonalny przełącznik tworzący zadanie do nauki w `Vikunji` przy sprawdzianie.
- **Cotygodniowy 0-tokenowy Radar Vikunji w `/reflect`:** zamiast osobnego rytuału przeglądowego, raz w tygodniu skrypt zbierający raportu `/reflect` odpyta API `Vikunji` osobnym, wąskim tokenem **tylko do odczytu** i wypisze krótkie podsumowanie:
  1. liczba nieuporządkowanych pozycji w `Inbox`,
  2. lista spraw `czekam` nieruszonych od ponad 14 dni (sygnał do ponaglenia),
  3. lista „ogonów” w `Osobiste` wiszących ponad 30 dni (decyzja w 15-minutowym oknie przeglądowym: załatwiam albo usuwam),
  4. najbliższe `Deadliny` na 14 dni do przodu.
- **Przyszłe usługi (`konzi-pulse`, `free-time-service`, Antigravity):** dzięki twardej granicy między zadaniami i kalendarzem oraz czystemu rozdziałowi `Święta` od `Rocznice i Okazje`, przyszłe mikroserwisy i automatyzacje otrzymują jednoznaczne dane wejściowe bez heurystyk i zgadywania.

---

## 5. Checklista wdrożenia i testów na żywo

- [x] Przebudować `Vikunję` (3 projekty `Inbox`/`Studia`/`Osobiste`, 3 etykiety `deadline`/`obietnica`/`czekam`, 6 filtrów stałych ze zweryfikowanym `Ogony` przy `filter_include_nulls: true`, 2 cykliczne opłaty + 1 ogon), zainstalować **Vicu** na `Galaxy S22+` i odciąć `HTTP Shortcuts` od zadań (zostają wyłącznie pod sterowanie homelabem).
- [x] Wygenerować i zaimportować czysty plik ICS `Święta` (**2026–2050**, 350 wpisów), utworzyć kolekcje `Święta` oraz `Rocznice i Okazje` w `Radicale` i zsynchronizować je w Kalendarzu Samsunga przez `DAVx5`.
- [x] Wykonać test wyświetlania urodzin i rocznic z `Kontakty (CardDAV)` przez `DAVx5` w systemowym Kalendarzu Samsunga *(zweryfikowano `2026-12-15`: sync na `g580` działa, ale Kalendarz Samsunga nie obsługuje warstwy urodzin dla kont `DAVx5` → decyzja o serwerowym syncu `CardDAV → CalDAV` do `Rocznice i Okazje`)*.
- [x] Przenieść i uporządkować bazę kontaktów na `CardDAV` (`Radicale` + `DAVx5`, domyślny zapis nowych kontaktów na `DAVx5`, tryb kategorii w `DAVx5`, audyt serwerowy `49/49` plików vCard 3.0 na `g580`), założyć izolowany kalendarz `Studia (WSIiZ)`, przemianować kolekcję `Praca i Studia` na `Praca`, zaimportować cykliczne bloki pracy (`2026–2030` z `EXDATE`) i 7 stałych okazji w `Rocznice i Okazje` oraz ustawić paletę kolorów AMOLED (`PROPPATCH`); do uzupełniania na bieżąco zostają daty urodzin w kontaktach.
- [x] *(gałąź `feat/radicale-carddav-sync`)* Przygotować w `homelab-infra` least-privilege ACL (`from_file`), skrypty `radicale-carddav-sync.py` i `radicale-wsiz-sync.py`, jednostki `systemd` oraz testy jednostkowe/integracyjne z mock serwerem DAV/ICS.
- [x] *(z Arch PC / Ansible, `2026-12-16`)* Dodano sekrety konta `radicale-sync` (`radicale_users.radicale-sync` + `radicale_sync_password`) oraz tajny link feedu (`radicale_wsiz_ics_url`) w `~/ops/secops/homelab/g580.sops.yml` + kopię w Bitwardenie, przeszło `ansible-lint --offline --profile production` (`0 failure, 0 warning`), wdrożono rolę `radicale` na `g580` (`ok=34, changed=16, failed=0`, drugi przebieg `changed=0`) oraz zweryfikowano `--dry-run`, uruchomienie na żywo obu usług `systemd` i ich pełną idempotencję (`radicale-wsiz-sync`: `165/165 unchanged`; `radicale-carddav-sync`: `created=2` → `unchanged=2`, `preserved_manual=7`, `0 warnings`).
- [ ] *(osobna sesja „psychologiczna”)* Ułożyć docelowy model codziennego używania **Vikunja + Vicu** od realnych spraw z głowy (uproszczenie etykiet i przypomnień, konfiguracja i widget **Vicu**, weryfikacja baterii `Nieograniczone`).
