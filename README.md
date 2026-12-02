# Morgenbriefing – Einrichtung (ca. 15 Minuten)

Jeden Werktag morgens erstellt GitHub automatisch dein dänisches Briefing (Text + MP3) und
legt es auf eine feste Webseite. Kostet nichts, verbraucht keine Claude-Tokens, dein PC kann aus sein.

## 1. Repository anlegen
1. Auf github.com oben rechts **+ → New repository**.
2. Name: `morgenbriefing` · **Public** auswählen (nur dann ist die Webseite kostenlos) · **Create repository**.

## 2. Dateien hochladen
1. Im neuen Repository auf **uploading an existing file** klicken.
2. Den Ordner **`briefing`** (aus der ZIP) und die Datei **`README.md`** hineinziehen → **Commit changes**.
3. Dann **Add file → Create new file**. Als Dateinamen genau eintippen:
   `.github/workflows/morgenbriefing.yml`
   (die Schrägstriche legen die Ordner automatisch an). Den Inhalt der gleichnamigen Datei aus der ZIP
   hineinkopieren → **Commit changes**.

## 3. Kostenlosen KI-Schlüssel holen (Pflicht: nur einer)
1. **aistudio.google.com/apikey** öffnen, mit Google-Konto anmelden → **Create API key** → kopieren.
2. Im Repository: **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `GEMINI_API_KEY` · Secret: den Schlüssel einfügen → **Add secret**.

Optional als Reserve, falls Gemini mal streikt (je ein kostenloses Konto, gleiches Vorgehen):
- `MISTRAL_API_KEY` – console.mistral.ai (Plan „Experiment“, kostenlos)
- `GROQ_API_KEY` – console.groq.com
- `OPENROUTER_API_KEY` – openrouter.ai (nur die „:free“-Modelle werden benutzt)

## 4. Webseite einschalten
**Settings → Pages → Build and deployment → Source: GitHub Actions**.

## 5. Ersten Lauf starten
1. Reiter **Actions** → ggf. „I understand my workflows, enable them“.
2. Links **Morgenbriefing** → rechts **Run workflow** → **Run workflow**.
3. Nach ca. 10–20 Minuten ist alles grün. Deine Seite:
   **https://DEIN-GITHUB-NAME.github.io/morgenbriefing/**
   (Auf dem Handy zum Startbildschirm hinzufügen.)

Ab dann läuft es automatisch Mo–Fr um 06:00 (Winter) bzw. 07:00 (Sommer).

## Anpassen
Alles steht in `briefing/config.yaml` (auf GitHub mit dem Stift-Symbol bearbeiten):
- **Stimme:** `da-DK-JeppeNeural` (Mann) oder `da-DK-ChristelNeural` (Frau), Tempo
- **Länge:** Anzahl Geschichten und Wörter pro Abschnitt
- **Quellen:** RSS-Adressen hinzufügen, ändern oder löschen

Unten auf der Seite unter „Om dagens briefing“ siehst du jeden Tag, welche Quellen funktioniert haben.

## Hinweise
- Quellen, die KI in ihrer robots.txt ausschließen, werden respektiert und übersprungen.
- Bezahlschranken werden nicht umgangen – es wird nur verwendet, was frei zugänglich ist.
- Die Seite ist öffentlich erreichbar, aber für Suchmaschinen gesperrt; nur wer den Link kennt, findet sie.
- Fehlgeschlagene Läufe meldet GitHub per E-Mail.
