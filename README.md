# ArioBot

Bot Telegram per un gioco di gruppo a punti con valuta virtuale ArioCoin.

Per una descrizione approfondita dei flussi di messaggi, comandi, reaction e classifiche, consulta [il documento sul funzionamento dell'applicazione](FUNZIONAMENTO.md).

## Installazione e avvio

Richiede Python 3.10 o successivo. Installa le dipendenze e avvia il bot:

```bash
python -m pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN="token-del-bot"
python -m ariobot
```

Configurazione facoltativa:

- `ARIOBOT_DATABASE`: percorso SQLite (predefinito `ariobot.sqlite3`).
- `ARIOBOT_TIMEZONE`: fuso orario della stagione (predefinito `Europe/Rome`).
- `ARIOBOT_GAME_YEAR`: anno della stagione; per impostazione predefinita è l'anno corrente nel fuso selezionato.
- `LOG_LEVEL`: livello dei log Python (predefinito `INFO`).

## Docker

Crea il file di configurazione locale e inserisci il token fornito da BotFather:

```bash
cp .env.example .env
```

Avvia il bot con Docker Compose:

```bash
docker compose up --build -d
```

Per seguire i log usa `docker compose logs -f ariobot`; per fermare il servizio usa `docker compose down`. Il database SQLite è salvato nel volume Docker `ariobot-data`, quindi resta disponibile dopo la ricreazione del container. Non usare `docker compose down -v` se vuoi conservare i dati: il comando elimina anche il volume. Il file `.env` e i database locali sono esclusi dall'immagine.

La stagione va dal 1 gennaio alle 00:00 fino alla mezzanotte tra il 24 e il 25 dicembre, ora locale: il 24 dicembre è quindi l’ultimo giorno di gioco. In ogni gruppo il gioco resta inattivo finché un amministratore non invia `/start`; chi non è amministratore riceve un messaggio di errore. Da quel momento vengono registrati i messaggi degli utenti e le reaction, mentre gli eventi precedenti all’avvio non assegnano punti. I messaggi inviati a nome di una chat non partecipano al gioco, anche se Telegram include un utente apparente; un amministratore anonimo può comunque avviare la partita. L’avvio non può essere ripetuto per azzerare o modificare la partita. Prima di pubblicare la classifica di mezzanotte, il bot redistribuisce tra i partecipanti le puntate Sisal del giorno, favorendo chi ha un saldo inferiore. Memorizza ogni chiusura e recupera quelle saltate dopo un riavvio; alla scadenza salva la classifica finale e annuncia il vincitore, oppure i vincitori ex aequo.

## Configurazione Telegram

Le risposte testuali del bot vengono salvate in una coda SQLite prima di essere inviate; dopo errori di rete o limitazioni Telegram il bot riprova automaticamente e recupera le voci pendenti al riavvio. Gli errori permanenti restano registrati nel database e nei log, senza bloccare gli altri messaggi. L’accodamento non condivide una transazione atomica con l’aggiornamento della partita: un arresto tra queste due operazioni non è recuperabile. Telegram non offre invii idempotenti: se il processo si interrompe dopo che Telegram ha ricevuto un messaggio ma prima che il bot ne registri la conferma, il retry può produrre un duplicato.

1. Crea il bot tramite BotFather e configura `TELEGRAM_BOT_TOKEN`.
2. Disattiva la modalità privacy del bot in BotFather (`/setprivacy` → `Disable`), altrimenti Telegram non gli consegna tutti i messaggi del gruppo.
3. Aggiungilo al gruppo come amministratore: Telegram richiede privilegi da amministratore per consegnare gli aggiornamenti sulle reaction di gruppo. Il bot richiede gli aggiornamenti `message_reaction` e registra la modifica solo se conosce già il messaggio originale.
4. In ciascun gruppo, un amministratore deve inviare `/start` per avviare la partita.

Nei gruppi il bot risponde agli sticker del set [PrliatorClub](https://t.me/addstickers/PrliatorClub): 💬 genera una battuta o un monologo con la grammatica `polygen/ario.grm`, 💦 una frase di Albert Corey con `polygen/albertcorey.grm` e 🥷 una frase dell’appuntato Camusso con `polygen/camusso.grm`. Le risposte funzionano anche se la partita non è stata avviata e, se la generazione non è disponibile, il bot invia una breve risposta di ripiego. Per ricevere gli sticker del gruppo, disattiva la modalità privacy in BotFather come indicato sopra.

Gli aggiornamenti delle reaction non sono retroattivi: messaggi precedenti all'avvio o non ricevuti dal bot non possono essere attribuiti. Le reaction anonime sono attribuite al messaggio reagito, non al partecipante che ha reagito.

## Regole e comandi

- Ogni utente viene inizializzato con 50 ArioCoin quando il bot registra il suo primo messaggio nel gruppo; sono esclusi i messaggi inviati a nome di una chat e l'account speciale usato da Telegram per gli amministratori anonimi.
- Prima di `/start` non vengono registrati messaggi e non è possibile usare le funzioni del gioco; dopo l'avvio, un nuovo `/start` non resetta la partita.
- Il testo, le didascalie e i media dei messaggi non vengono salvati. SQLite conserva solo ID del gruppo e del messaggio, autore, data, profilo Telegram minimo, saldi, stato Sisal, segreti del giorno, transazioni, puntate Sisal e risultati delle sfide.
- Ogni occorrenza della reaction segreta del giorno aggiunta a un messaggio vale 10 ArioCoin per l'autore; se viene rimossa, le 10 monete vengono stornate. La reaction del giorno non si ripete in due giorni consecutivi nello stesso gruppo.
- `/indizio`: riceve l'indovinello del giorno senza rivelare la reaction.
- `/invia @username numero` (anche senza `@`): trasferisce ArioCoin a un utente già registrato nel gruppo. Si può anche menzionare il suo nome tramite Telegram, usare un ID Telegram noto oppure rispondere a un suo messaggio con `/invia numero`.
- `/ruba @username numero` (anche senza `@`): avvia una sfida a tre dadi contro un utente registrato; sono supportati anche una menzione Telegram, un ID noto o una risposta al suo messaggio con `/ruba numero`. L'attaccante deve avere almeno il doppio dell'importo indicato: con 3 dadi vinti ruba l'importo, con 2 la sfida è patta, con 1 perde l'importo e con 0 perde il doppio.
- `/classifica`: mostra i saldi correnti usando i nomi visualizzati, senza taggare gli utenti; gli ID non sono mostrati.
- `/startSisal` e `/stopSisal`: attivano o disattivano Sisal nel gruppo; sono riservati agli amministratori.
- `/sisal`: fa scegliere al bot da 1 a 5 numeri distinti casuali tra 1 e 50 per 1 ArioCoin. Con `/sisal 1 2 3` si possono scegliere da 1 a 5 numeri: la puntata costa rispettivamente 1, 2, 4, 8 o 16 ArioCoin. Vengono estratti 6 numeri distinti. I premi per 1, 2, 3, 4 o 5 numeri indovinati sono 3, 11, 112, 3.220 e 353.130 ArioCoin. A mezzanotte il totale delle puntate del giorno viene redistribuito tra tutti gli utenti registrati entro quel giorno, con quote proporzionali maggiori per chi ha un saldo più basso; Sisal è disattivato inizialmente e ogni gruppo ne gestisce lo stato in modo indipendente.
- `/help`: mostra le regole del gioco.
- `/camusso`: genera una frase dell'appuntato Camusso con Polygen nei gruppi, anche prima dell'avvio della partita.
- `/start`: avvia la partita nel gruppo; è riservato agli amministratori.

All'apertura, una migrazione automatica rimuove dai database esistenti l'account Telegram speciale degli amministratori anonimi: cancella i suoi utenti, messaggi e transazioni e lo esclude dalle classifiche giornaliere e finali già salvate. La migrazione è ripetibile e non modifica o ricalcola i saldi degli altri utenti; conserva inoltre i dati non riferiti a quell'account. I gruppi presenti nei database creati con versioni precedenti non risultano avviati: serve comunque `/start`. Messaggi e reaction precedenti all'avvio non generano nuovi punti.

La valuta è virtuale e non ha valore monetario. Gli username possono cambiare o mancare: il comando con username usa l'ultimo username registrato dal bot nel gruppo; per chi non ne ha uno, usa una menzione Telegram, un ID Telegram noto o una risposta al suo messaggio. Le classifiche giornaliere e quella finale taggano gli utenti; `/classifica` mostra invece solo i nomi visualizzati, senza collegarli ai profili Telegram. Se più utenti registrati corrispondono allo stesso username, usa una menzione, l'ID noto o la risposta. Il destinatario deve avere già scritto nel gruppo dopo l'avvio della partita.

## Test

Esegui i test del motore SQLite, senza token o connessione Telegram:

```bash
python -m unittest discover -s tests -v
```

## Grammatica Polygen

La grammatica `polygen/ario.grm` genera monologhi da bar e battute originali, con un narratore sicuro di sé, analogie improbabili e amici che provano a interromperlo. La grammatica `polygen/camusso.grm` genera invece frasi dell'appuntato Camusso ed è usata dal comando `/camusso`. Per generare cinque testi, mostrare le informazioni sulla grammatica o ottenere una sola battuta:

```bash
polygen/polygen -X 5 polygen/ario.grm
polygen/polygen -info polygen/ario.grm
polygen/polygen -S Frase polygen/ario.grm
polygen/polygen polygen/camusso.grm
```

L'eseguibile incluso è per Linux x86 a 32 bit; il container installa il runtime a 32 bit necessario su Linux x86_64. Su piattaforme non compatibili serve un eseguibile Polygen adatto. I test della grammatica lo saltano se il binario incluso non è eseguibile nell'ambiente corrente.

La grammatica indipendente `polygen/albertcorey.grm` genera frasi brevi e autonome che condensano con ironia lo spirito di Albert Corey. Per generare cinque varianti o mostrarne le informazioni:

```bash
polygen/polygen -X 5 polygen/albertcorey.grm
polygen/polygen -info polygen/albertcorey.grm
```
