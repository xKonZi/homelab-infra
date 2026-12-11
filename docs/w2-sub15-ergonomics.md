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

### Klient mobilny i cięcie tarcia na Androidzie

- **Klient główny na `Galaxy S22+`:** natywna aplikacja **Vicu** (Kotlin / Jetpack Compose / Material 3, tryb *offline-first*, natywne widgety, lokalne przypomnienia). Jednorazowo w One UI należy ustawić oszczędzanie baterii dla **Vicu** na **Nieograniczone**, aby lokalne powiadomienia o terminach nie przychodziły z opóźnieniem.
- **Co usuwamy z telefonu:**
  - PWA `Vikunji` w Firefoksie (brak trybu offline i zbędne tarcie przy codziennym odhaczaniu),
  - kafelek `+ Zakupy` w `HTTP Shortcuts`,
  - pomysł osobnego kafelka `Co teraz?` w `Termux:Widget` (zastępuje go natywny widget **Vicu**).
- **Los pozostałych kafelków `HTTP Shortcuts`:** do decyzji po 2-minutowym teście szybkiego dodawania i widgetu w **Vicu** (zostają wyłącznie wtedy, gdy realnie skracają czas zapisu poniżej możliwości widgetu).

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
| **`Praca i Studia`** *(istnieje)* | Blok pracy liczony w realnych godzinach bez dojazdów (osobna reguła cykliczna dla krótszego dnia w tygodniu); cały plan zajęć na semestr rozpisany z salami / oznaczeniem `Online` w polu Lokalizacja + wyróżnione wpisy `EGZAMIN` / `ZALICZENIE` | **Zajęty** | Praca: **brak** *(przy urlopie/L4 kasowane jest wyłącznie pojedyncze wystąpienie)*; Egzaminy: 1 dzień + 1 h przed; zwykłe zajęcia: brak lub 15 min przed |
| **`Święta PL`** *(nowa)* | Wyłącznie 14 polskich dni ustawowo wolnych od pracy (w tym wolna Wigilia `24.12`), zaimportowane z czystego pliku ICS (2026–2030) | **Wolny** | **Brak** — jednoznaczny sygnał dla przyszłego `free-time-service`, że tego dnia nie obowiązuje blok pracy |
| **`Rocznice i Okazje`** *(nowa)* | Dzień Matki, Dzień Ojca, Dzień Kobiet, rocznice i ważne daty rodzinne | **Wolny** | **5–7 dni przed o 18:00**; edytowalna prosto z telefonu, nigdy nie znosi bloku pracy i nie zaśmieca `Osobistego` |
| **`Kontakty (CardDAV)`** *(istnieje)* | Książka adresowa z datami urodzin wpisanymi w kartach kontaktów | — | Jedno źródło prawdy przy imporcie kontaktów; do weryfikacji, czy Kalendarz Samsunga wyświetla urodziny z konta `DAVx5` |

---

## 4. Gotowość pod integracje i dalszy rozwój

- **Cotygodniowy 0-tokenowy Radar Vikunji w `/reflect`:** zamiast osobnego rytuału przeglądowego, raz w tygodniu skrypt zbierający raportu `/reflect` odpyta API `Vikunji` osobnym, wąskim tokenem **tylko do odczytu** i wypisze krótkie podsumowanie:
  1. liczba nieuporządkowanych pozycji w `Inbox`,
  2. lista spraw `czekam` nieruszonych od ponad 14 dni (sygnał do ponaglenia),
  3. lista „ogonów” w `Osobiste` wiszących ponad 30 dni (decyzja w 15-minutowym oknie przeglądowym: załatwiam albo usuwam),
  4. najbliższe `Deadliny` na 14 dni do przodu.
- **Przyszłe usługi (`konzi-pulse`, `free-time-service`, Antigravity):** dzięki twardej granicy między `deadline`, `obietnica`, `czekam` i czystym rozdziałem `Święta PL` od `Rocznice i Okazje`, przyszłe mikroserwisy i automatyzacje otrzymują jednoznaczne dane wejściowe bez heurystyk i zgadywania.
- **Mobilny router `+ Zrzut` (`HTTP Shortcuts`):** po przetestowaniu widgetów **Vicu** warto rozważyć jeden wspólny kafelek-menu w `HTTP Shortcuts` kierujący wpis bezpośrednio do `Vikunji` albo do `/brain-dump` w `konzi-core` (omijając ~30-sekundowe uruchamianie PWA Antigravity na telefonie).

---

## 5. Checklista wdrożenia i testów na żywo

- [ ] Zainstalować **Vicu** na `Galaxy S22+`, ustawić baterię aplikacji na **Nieograniczone** i usunąć PWA `Vikunji` z telefonu.
- [ ] Wykonać 2-minutowy test widgetu **Vicu** na filtrze `Deadliny` (sprawdzić sortowanie rosnąco po dacie końcowej oraz czy widget wyświetla liczbę pozostałych dni; zdecydować o losie pozostałych kafelków `HTTP Shortcuts` i usunąć `+ Zakupy`).
- [ ] Przebudować `Vikunję` zgodnie z Sekcją 2: 3 projekty (`Inbox`, `Studia`, `Osobiste` + usunięcie `Dom i Zakupy`), 3 etykiety (`deadline`, `obietnica`, `czekam`), 6 filtrów stałych (w tym weryfikacja `Ogony` z `filter_include_nulls: true`) oraz 2 cykliczne opłaty.
- [ ] Wygenerować czysty plik ICS `Święta PL` (2026–2030), utworzyć kolekcje `Święta PL` oraz `Rocznice i Okazje` w `Radicale`, wpisać bloki pracy bez dojazdów oraz plan zajęć na semestr z salami/`Online`.
- [ ] Wykonać 1-minutowy test wyświetlania urodzin z `Kontakty (CardDAV)` przez `DAVx5` w systemowym Kalendarzu Samsunga.
