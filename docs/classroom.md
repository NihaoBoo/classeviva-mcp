# Collegare Google Classroom

Il login Google è separato sia dalla password Spaggiari sia da `remote-setup`,
che autorizza i client a collegarsi al MCP. Il MCP non chiede la password Google.

1. Nel tuo progetto [Google Cloud](https://console.cloud.google.com/) abilita l'API
   (**API e servizi -> Libreria -> Google Classroom API -> Abilita**), poi
   inizializza **Google Auth Platform -> Panoramica -> Inizia**:
   - Nome app (es. `ClasseViva MCP`), email assistenza e contatto dell'account scolastico.
   - **Pubblico:** scegli **Interno** se l'organizzazione Google Workspace lo consente
     (consigliato: evita la scadenza ogni 7 giorni); altrimenti scegli **Esterno** e
     aggiungi il tuo account scolastico in **Pubblico -> Utenti di test**.
2. Vai in **Google Auth Platform -> Client -> Crea client**, scegli tipo
   **App desktop** (`Desktop app`) e clicca **Scarica JSON**. Non incollarlo in
   chat e non aggiungerlo al repository.
   *(Scorciatoia CLI: `classeviva-mcp classroom setup` stampa i passi e apre le due pagine Console.)*
3. Sul computer che esegue il MCP e ha accesso al browser, esegui:

   ```bash
   classeviva-mcp classroom login --shred-file
   ```

   Il comando cerca automaticamente il `client_secret*.json` più recente in `Downloads`
   (puoi comunque specificarlo con `--client-secrets /percorso/client_secret.json`) e, con
   `--shred-file`, elimina il file dai Download subito dopo aver salvato il grant nel Keyring.

4. Seleziona l'account scolastico e concedi i permessi. Il listener si apre per
   il solo login su `127.0.0.1`, con porta casuale. Il codice torna al programma
   nel browser; non devi copiarlo. Il programma non ha più bisogno del JSON
   originale dopo il login: conserva nella memoria sicura solo i dati
   necessari al rinnovo.

> **Se l'istituto blocca OAuth sul dominio scolastico:** prova creando il progetto
> su un account Google personale con **Esterno** + account scolastico nei *Test users*;
> se l'admin Workspace blocca anche le app esterne, usa `classeviva-mcp set-classroom-url`
> (solo scadenze iCal) e leggi eventuali PDF già aperti tramite Drive/browser.

Il flusso usa **Authorization Code con PKCE S256 e `state`**, browser di
sistema, e quattro scope in sola lettura: `classroom.courses.readonly`,
`classroom.coursework.me.readonly`, `classroom.courseworkmaterials.readonly` e
`classroom.announcements.readonly`.
Gli access token sono effimeri e non vengono dati all'agente. Se la scuola
blocca l'app, chiedi all'amministratore di approvare il **client OAuth**;
non pubblicare il calendario e non tentare di aggirare il blocco.

`get_homework` usa le scadenze dei corsi attivi; `search_materials` cerca
metadati di allegati dei compiti e dei post Materiali; `get_classroom_announcements`
legge gli annunci testuali dello Stream (disponibile anche da CLI via
`classeviva-mcp homework`, `materials`, `announcements --compact`). Le ricerche seguono le
pagine Google fino ai limiti operativi; se una parte non si può verificare,
lo dicono in `warnings`. I file Drive si aprono con il link originale,
secondo i permessi del tuo account. Il MCP non usa scope Drive, Google Picker
né esportazione PDF da Google Docs. Se il download è consentito, puoi
fornire un singolo file scaricato da te al client.

## Scollegare Classroom o pulire un PC pubblico

```bash
classeviva-mcp classroom logout                  # scollega solo Classroom
classeviva-mcp wipe --yes --remove-downloads     # cancella OGNI dato, Keyring e JSON Download
```

Rimuove il collegamento Google gestito, prova a revocare il grant, e rimuove
anche i vecchi token e l'eventuale iCal salvato. Non scollega ClasseViva. Se
la revoca Google non è confermata, il comando lo segnala e indica
[le connessioni del tuo account Google](https://myaccount.google.com/permissions).
Revocare un grant può coinvolgere gli altri client dello stesso progetto
Google Cloud. Il comando non effettua logout dal browser.

## Alternativa iCal privata

Se la scuola rende disponibile l'indirizzo iCal **segreto**, configuralo con
`classeviva-mcp set-classroom-url` e incollalo solo nel terminale, quando viene
chiesto con input nascosto. Non usare un calendario pubblico. iCal contiene
solo scadenze: viene usato se l'API non è configurata o risponde in modo
incompleto. Le vecchie variabili `CLASSROOM_ICAL_URL` e `GOOGLE_ACCESS_TOKEN`
sono ancora lette a runtime; rimuovile manualmente al logout.

Riferimenti: [OAuth desktop Google](https://developers.google.com/identity/protocols/oauth2/native-app) ·
[Controlli Workspace per l'accesso delle app](https://support.google.com/a/answer/7281227).
