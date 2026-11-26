# Microsoft To Do → Google Tasks

`migrate_todo.py` importa il database locale `todosqlite.db` in Google Tasks.

## Cosa viene convertito

- ogni lista di Microsoft To Do diventa una task list Google;
- i gruppi di liste vengono preservati come prefisso, ad esempio
  `[Alimentazione] Ricette`;
- ogni attività mantiene titolo, note, stato completato e scadenza;
- i passi/checklist diventano attività figlie;
- priorità, promemoria, ricorrenza e identificativi sorgente, quando presenti,
  vengono conservati nelle note perché l'API Google Tasks non espone questi
  campi come proprietà native;
- allegati e collegamenti non vengono scaricati; i metadati disponibili vengono
  riportati nelle note.

Le attività eliminate e quelle appartenenti a liste eliminate non vengono
importate. Il file di stato consente di interrompere e riprendere il processo
senza creare nuovamente gli elementi già importati.

## Preparazione OAuth2

1. Aprire [Google Cloud Console](https://console.cloud.google.com/).
2. Creare o selezionare un progetto e abilitare **Google Tasks API**.
3. Configurare la schermata di consenso OAuth.
4. In **Credenziali**, creare un client OAuth di tipo **Applicazione desktop**.
5. Scaricare il JSON, rinominarlo `credentials.json` e salvarlo accanto allo
   script.

Installare le dipendenze:

```powershell
python -m pip install -r requirements.txt
```

## Uso

Prima eseguire sempre il controllo senza scritture:

```powershell
python .\migrate_todo.py --database .\todosqlite.db --dry-run
```

Il flag `--dry-run` è facoltativo: l'assenza di `--apply` è già sicura.
Per importare:

```powershell
python .\migrate_todo.py --database .\todosqlite.db --apply
```

Su Windows evitare `py` se sono installate più versioni: nel terminale usato,
`py` può selezionare una versione diversa da quella in cui `pip` ha installato
le dipendenze. Lo script mostra nel messaggio d'errore il percorso esatto
dell'interprete attivo.

Al primo avvio si apre il browser per autorizzare l'account Google. Il token è
salvato in `token.json`; lo stato per la ripresa è in `import-state.json`.
Tra due scritture viene applicata una pausa predefinita di 1,25 secondi per
rispettare la quota di Google. In caso di `Quota Exceeded`, il programma attende
circa un minuto e riprova automaticamente. È possibile modificare la pausa con
`--request-delay`, ad esempio `--request-delay 1.5`.

Durante l'importazione lo standard output mostra la fase corrente e, per ogni
elemento nuovo, titolo e avanzamento (`liste`, `task` o `passi/checklist`).
Gli elementi già importati vengono saltati; per non rendere eccessivamente
verbosa una ripresa vengono riepilogati ogni 25 elementi.

Proteggere `credentials.json`, `token.json` e `import-state.json`: contengono
rispettivamente credenziali applicative e/o autorizzazioni e identificativi del
proprio account.

Per forzare una nuova importazione, usare un file `--state` diverso. Eliminare
manualmente lo stato esistente senza eliminare anche gli elementi già creati
causerebbe duplicati al successivo avvio.
