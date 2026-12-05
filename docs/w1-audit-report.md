# Raport audytu workflowu — Etap W1 (`g580`)

- **Data migawki:** 2026-12-05
- **Okres obserwacji:** 2026-11-29 – 2026-12-05 (~7 dni)
- **Werdykt:** **GO dla Etapu W2 (Pilot QoL)**

> **Uwaga:** Niniejszy raport jest datowaną migawką z okresu próbnego W1 i **nie** nadpisuje decyzji architektonicznych (których źródłem prawdy pozostają wpisy ADR w `konzi-core`). Pozycje wymienione w sekcji *Odłożone / do powrotu* pozostają otwarte.

---

## 1. Podsumowanie i werdykt

**GO dla Etapu W2 (Pilot QoL).** Główny cel Etapu W1 — potwierdzenie stabilności 24/7 fundamentu infrastruktury (`g580`, Antigravity Hub w `systemd --user`, bateria jako UPS, backup Restic oraz automaty 0-tokenowe) — został w pełni osiągnięty. Codzienny workflow między stacją roboczą (Arch PC) a serwerem działa płynnie i bezobsługowo, a zidentyfikowane tarcia dotyczą wyłącznie ergonomii na urządzeniach mobilnych i nie blokują wdrożenia usług Etapu W2.

---

## 2. Telemetria z `g580` (zweryfikowana 2026-12-05)

| Obszar | Zaobserwowany stan (2026-12-05) |
| :--- | :--- |
| **Uptime hosta** | `7 dni, 4 h 10 min` (load average: `0.10, 0.14, 0.13`) |
| **`antigravity-hub.service`** | Aktywna nieprzerwanie od `2026-11-29 15:32:03 CET` (6 dni), zarządzana przez `systemd --user` (`MemoryHigh: 2.0G`, `MemoryMax: 3.0G`), bieżący RAM `436.7 MiB` (szczyt `517.5 MiB`), wersja `2.35.1` (zachowana poprzednia `2.33.0-x64`, `pruned_versions: []`) |
| **RAM / Swap systemu** | `6814.0 MB` dostępnego z `7839.6 MB`; swap `0 MB` użyte (`8015.5 MB` wolne) |
| **Dyski** | `/` `14.3%` (`8.37 / 58.76 GB`), `/srv` `0.0%` (`0.0 / 58.76 GB`) |
| **Zasilanie / UPS** | AC podłączone, bateria `59%`, `conservation_mode = 1`, `battery-ups-guard.timer` aktywny |
| **Sieć (Tailscale)** | `Running` (`tun: true`, wersja `1.104.7`) |
| **Backup Restic** | `success` (kod wyjścia `0`), ostatni przebieg `2026-12-05 03:35:21 CET` |
| **Automaty 0-tokenowe** | `homelab-healthcheck.timer`, `agy-chat-archiver.timer`, `konzi-reflect-collect.timer` aktywne i działające zgodnie z harmonogramem; `latest.json` ma status `ok`, `warnings: []` |

---

## 3. Ocena codziennego workflowu (UX i praktyka)

- **Arch PC ↔ `g580` (`SSH: g580`):** bardzo dobry workflow, stabilna praca bez blokerów w codziennym użyciu.
- **Galaxy S22+ ↔ `g580` (Remote Control jako PWA przez Firefox):** połączenie stabilne i użyteczne w pracy — wykorzystywane głównie do szybkich zapytań `/btw` dotyczących własnego ekosystemu i homelabu. Ergonomia mobilnego UI jest jednak słabsza; szybki `/brain-dump` z telefonu zajmował ponad 15 sekund ze względu na czas ładowania aplikacji, przez co w praktyce wygodniejsze okazało się trzymanie otwartej karty w przeglądarce i zbiorcze dopisywanie notatek.
- **Galaxy Tab S10 Lite:** niekonfigurowany w okresie testowym.
- **Utrzymanie i automatyzacja:** praca w pełni bezobsługowa; brak zgłoszonych tarć przy synchronizacji Gita, aktualizacjach binarki czy działaniu timerów.

---

## 4. Odłożone / do powrotu (nieodrzucone)

- Poprawa ergonomii szybkiego capture z telefonu (np. lekki mobilny quick-capture bez konieczności ładowania pełnego UI Remote Control przy jednozdaniowych wrzutkach).
- Konfiguracja i testy na **Galaxy Tab S10 Lite** (DeX / przeglądarka).
- Powiadomienia push o stanie backupów, UPS i healthchecka (naturalnie do zaadresowania przez `ntfy` w Etapie W2).
- Podpięcie `~/.local/state/homelab-health/latest.json` do `recap_collect.py` w `konzi-core` (niezależnie, bez blokowania W2).

---

## 5. Następny krok

Start **Etapu W2 (Pilot QoL)** — `SOPS + age`, `Radicale`, `Vikunja`, `ntfy`.

---

## Autorstwo

- **KonZi (`Konrad`)**: codzienne testy w okresie próbnym, obserwacje UX na Arch PC i Galaxy S22+, decyzja **GO** dla Etapu W2.
- **Antigravity**: zebranie telemetrii z `g580` i redakcja raportu audytowego.
