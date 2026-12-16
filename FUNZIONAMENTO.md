# Funzionamento di ArioBot

Questo documento descrive il comportamento implementato da ArioBot: come vengono trattati i messaggi e i comandi dei gruppi, come gli update delle reaction diventano transazioni, come vengono calcolate e pubblicate le classifiche e cosa accade alla fine della stagione.

## In breve: flusso di una partita

1. Il bot riceve gli update Telegram secondo i permessi e le impostazioni di privacy configurati.
2. In ciascun gruppo la partita resta inattiva finché un amministratore o il proprietario non invia `/start` durante la stagione.
3. Dopo l'avvio, il bot registra i metadati dei messaggi degli utenti e inizializza a 50 ArioCoin il saldo di chi scrive per la prima volta. I messaggi inviati a nome di una chat sono ignorati, anche se l'update include un utente apparente.
4. Per ogni gruppo e giorno viene memorizzata una reaction segreta. Le modifiche a quella reaction su un messaggio registrato generano accrediti o storni per l'autore del messaggio.
5. Alle 00:00 nel fuso configurato vengono redistribuite le puntate Sisal del giorno appena concluso, poi viene chiusa e pubblicata la classifica reaction.
6. Il 24 dicembre è l'ultimo giorno utile. Alle 00:00 del 25 dicembre viene chiusa la classifica del 24 e viene salvato e annunciato il risultato finale.

## Avvio e ambito della partita

La partita è separata per gruppo: l'identificativo Telegram del gruppo è la chiave usata per isolare utenti, messaggi, segreti giornalieri, transazioni, sfide e classifiche. Avviare il gioco in un gruppo non lo avvia negli altri.

`/start` può essere usato soltanto in un gruppo o supergruppo e solo da un amministratore o dal proprietario. Per gli account normali, il bot recupera da Telegram l'elenco degli amministratori e verifica che contenga l'ID del mittente prima di cambiare lo stato. Se Telegram non consente la verifica, il bot registra l'errore nei log, invita a riprovare e non avvia la partita. Anche un amministratore anonimo può avviare il gioco: Telegram invia il comando a nome della chat del gruppo e il bot accetta il mittente solo se la chat mittente coincide con quella corrente e il messaggio non è un inoltro automatico. I messaggi inviati a nome di un'altra chat non autorizzano l'avvio. Un avvio riuscito registra l'ora locale del messaggio `/start`. Un secondo avvio non modifica la data, i saldi o lo stato esistenti.

La partita può essere avviata solo nella stagione configurata. Il periodo attivo inizia il 1 gennaio alle 00:00 e termina in modo esclusivo il 25 dicembre alle 00:00: tutto il 24 dicembre è quindi giocabile. Le date e gli orari sono valutati nel fuso orario configurato, predefinito `Europe/Rome`.

Prima dell'avvio, i messaggi ordinari non creano utenti o record e le funzioni che richiedono la partita attiva non operano. Gli update reaction relativi a gruppi non avviati vengono ignorati. Per i database creati con versioni precedenti la migrazione automatica elimina l'account Telegram speciale usato dagli amministratori anonimi: rimuove i relativi utenti, messaggi e transazioni e filtra tale account dalle fotografie giornaliere e finali già salvate. La migrazione è ripetibile; gli altri dati e saldi non vengono cancellati o ricalcolati. I gruppi preesistenti non vengono considerati avviati: un amministratore deve comunque inviare `/start`.

## Quando arriva un messaggio

Il bot registra i messaggi di gruppo e supergruppo tramite un gestore generale. I messaggi con `sender_chat` (pubblicati a nome di una chat) e quelli dell'ID speciale Telegram per amministratori anonimi vengono ignorati, anche quando l'update fornisce un utente apparente. Ciò non impedisce a un amministratore anonimo di inviare `/start`. Per gli altri messaggi, dopo aver verificato che il gruppo sia avviato, che il messaggio ricada nella stagione e che il suo orario non preceda l'avvio, il motore:

- associa il messaggio all'autore tramite ID Telegram;
- aggiorna username e nome visualizzato dell'utente;
- crea l'utente con saldo iniziale di 50 ArioCoin se non era ancora registrato;
- memorizza ID del gruppo e del messaggio, ID dell'autore, data e ora locali e giorno locale.

Il testo, le didascalie, i contenuti multimediali e gli allegati non vengono salvati nel database. I messaggi non producono una risposta automatica. Anche i messaggi che contengono comandi passano dal gestore generale; pertanto, se la partita è attiva, vengono registrati come metadati proprio come gli altri messaggi, ma il loro contenuto non viene persistito. Il messaggio `/start` può diventare il primo messaggio registrato dall'amministratore, perché il suo orario coincide con quello usato per avviare la partita.

I messaggi inviati prima dell'avvio non vengono recuperati retroattivamente. Una reaction può essere attribuita solo se il messaggio corrispondente è già presente nel database.

## Comandi

I comandi di gioco sono destinati ai gruppi e vengono eseguiti solo quando arrivano come nuovi messaggi: modificare un messaggio che contiene un comando non lo esegue di nuovo. `/help` può essere richiesto anche prima dell'avvio; gli altri comandi che dipendono dalla partita segnalano che deve essere avviata o che non è attiva.

| Comando | Comportamento |
| --- | --- |
| `/start` | Avvia la partita una sola volta nel gruppo. È riservato ad amministratori e proprietario; fuori stagione non avvia il gioco. |
| `/help` | Mostra le regole e i comandi. Non richiede che la partita sia già avviata. |
| `/indizio` | Restituisce l'indovinello relativo alla reaction segreta del giorno corrente, se il gruppo è avviato e la stagione è attiva. Non rivela direttamente la reaction. |
| `/invia @username numero` (anche senza `@`), menzione Telegram, ID, oppure `/invia numero` in risposta a un messaggio | Trasferisce ArioCoin dal saldo dell'autore del comando a un utente registrato nello stesso gruppo. L'importo deve essere positivo; mittente e destinatario devono essere diversi e il mittente deve avere fondi sufficienti. |
| `/ruba @username numero` (anche senza `@`), menzione Telegram, ID, oppure `/ruba numero` in risposta a un messaggio | Avvia una sfida a tre dadi contro un utente registrato nello stesso gruppo. L'attaccante deve avere almeno il doppio dell'importo indicato e il difensore almeno l'importo indicato; i dadi vengono ordinati in modo decrescente e confrontati per posizione. |
| `/startSisal` | Attiva Sisal nel gruppo; è riservato agli amministratori e al proprietario. Sisal è inizialmente disattivato e lo stato è indipendente per gruppo. |
| `/stopSisal` | Disattiva Sisal nel gruppo; è riservato agli amministratori e al proprietario. Le puntate già registrate restano valide e una riconsegna del loro update restituisce lo stesso risultato. |
| `/sisal` | Gioca 1 ArioCoin e fa scegliere al bot da 1 a 5 numeri interi distinti casuali tra 1 e 50; richiede una partita avviata, stagione attiva, Sisal abilitato e saldo sufficiente. |
| `/sisal 1 2 3` | Punta da 1 a 5 numeri interi distinti scelti dall'utente tra 1 e 50; richiede una partita avviata, stagione attiva, Sisal abilitato e saldo sufficiente. Estrae 6 numeri distinti tra 1 e 50 e mostra immediatamente il risultato. |
| `/classifica` | Mostra gli utenti ordinati per saldo corrente. Non è la classifica delle sole reaction del giorno; è disponibile dopo l'avvio anche quando la stagione non è più attiva. |

Il destinatario di `/invia` e `/ruba` può essere indicato con `@username` o username senza `@`, selezionato come menzione Telegram (utile per nomi visibili con spazi o per chi non ha username), identificato da un ID Telegram noto, oppure scelto rispondendo a un suo messaggio. La classifica mostra gli username oppure, se assenti, i nomi visibili collegati ai rispettivi profili Telegram tramite ID; l'ID non compare nel testo. La ricerca per username non distingue maiuscole e minuscole e usa l'ultimo profilo registrato dal bot nel gruppo; se più utenti corrispondono, il comando viene rifiutato e occorre usare una menzione, un ID noto o una risposta. In ogni caso il destinatario deve risultare già registrato nel database del gruppo (normalmente perché ha scritto un messaggio dopo l'avvio). Non è possibile trasferire o sfidare un messaggio inviato a nome di una chat, né inviare o avviare una sfida da un comando pubblicato a nome di una chat. ID e importo devono essere interi positivi rappresentabili da SQLite; il bot risponde con un errore se la sintassi o le regole dell'operazione non sono rispettate.

I trasferimenti non creano nuovi utenti e non cambiano la somma dei saldi del gruppo: generano una transazione di uscita per il mittente e una di entrata per il destinatario. Non contribuiscono alla classifica giornaliera delle reaction, ma sono inclusi nei saldi usati per `/classifica` e per il risultato finale.

Sisal addebita 1 ArioCoin se il comando non contiene numeri: il bot ne sceglie casualmente da 1 a 5, senza variare il costo. Se i numeri sono scelti dall'utente, il costo è 1, 2, 4, 8 o 16 ArioCoin rispettivamente per 1, 2, 3, 4 o 5 numeri. Il premio lordo dipende dal numero di corrispondenze: 1 corrispondenza paga 3 ArioCoin, 2 ne pagano 11, 3 ne pagano 112, 4 ne pagano 3.220 e 5 ne pagano 353.130; zero corrispondenze non paga premi. Il bot mostra numeri scelti ed estratti, corrispondenze, costo, premio e saldo aggiornato. Estrazione, addebito, eventuale premio, puntata e transazioni contabili vengono salvati atomicamente e l'ID dell'update rende l'operazione idempotente.

A mezzanotte la somma lorda delle puntate Sisal del giorno (i costi addebitati, non i premi vinti) viene ripartita fra tutti gli utenti che risultano registrati nel gruppo entro quel giorno, anche se non hanno scommesso. Ordinando i partecipanti per saldo crescente, il peso parte da N per il saldo minore e scende di uno a ogni posizione; gli utenti a pari saldo condividono il peso della prima posizione occupata. Le quote sono proporzionali ai pesi, intere e sommano esattamente il montepremi: gli eventuali resti vengono assegnati in ordine di resto decrescente, poi al saldo minore e infine all'ID utente minore. L'operazione, i relativi accrediti contabili e la fotografia della giornata sono atomici e idempotenti; puntate con data di una giornata già chiusa vengono rifiutate, mentre la riconsegna di una puntata già registrata restituisce il risultato salvato. Se il bot recupera una chiusura mancata dopo un riavvio, i pesi usano i saldi disponibili al momento del recupero, perché non vengono conservate fotografie storiche complete dei saldi.

La sfida `/ruba` usa tre dadi a sei facce per giocatore; dopo averli ordinati dal più alto al più basso, ogni posizione vinta dall'attaccante richiede un valore strettamente maggiore del dado avversario (in caso di parità vince il difensore). Se l'attaccante vince tutti e tre i confronti, riceve dal difensore l'importo indicato (**vittoria**); se ne vince due, non cambia alcun saldo (**patta**); se ne vince uno, paga l'importo indicato al difensore (**perdita**); se non ne vince nessuno, paga il doppio dell'importo (**disfatta**). Prima dei tiri il motore verifica che l'attaccante possa coprire il doppio e che il difensore possa pagare l'importo in caso di vittoria; se i fondi o i limiti SQLite non consentono uno degli esiti, la sfida viene rifiutata senza tirare i dadi. Tiri, esito ed eventuali movimenti sono registrati in un'unica transazione, così una riconsegna dello stesso update non ripete la sfida.

## Reaction segreta e update Telegram

Il segreto è scelto separatamente per gruppo e giorno e viene salvato in SQLite insieme al relativo indizio. La scelta avviene al primo accesso al segreto di quel giorno, ad esempio quando qualcuno chiede `/indizio` oppure quando arriva un update reaction. Una volta scelto, il valore resta lo stesso anche dopo il riavvio. Lo storico del gruppo ricostruisce il ciclo corrente: ogni reaction configurata viene usata una volta prima che il pool si esaurisca e possa iniziare un nuovo ciclo. All'inizio del nuovo ciclo la reaction del giorno precedente viene evitata, se sono disponibili alternative. Le reaction non più configurate non fanno parte del pool; le giornate già salvate restano invariate. Una richiesta per una data passata considera soltanto i segreti delle date precedenti e non modifica quelli già assegnati.

Con la configurazione predefinita, la selezione avviene tra `🎃`, `💩`, `❤️`, `🔥`, `🌚`, `🦄`, `🗿`, `🤔`, `☃`, `🎉`, `🍾` e `🎄`. Il gestore pubblico dell'indizio restituisce soltanto il testo dell'indovinello; la reaction effettiva non è inclusa nella risposta.

Quando Telegram invia un update reaction, il bot:

1. accetta soltanto update provenienti da gruppi o supergruppi;
2. converte l'ora dell'update nel fuso orario della partita e usa il relativo giorno locale;
3. cerca il messaggio tramite coppia gruppo/ID messaggio; se non lo conosce, ignora l'update;
4. confronta le reaction precedenti e quelle nuove, contando le occorrenze della reaction segreta;
5. applica al saldo dell'autore del messaggio la differenza tra il nuovo e il vecchio conteggio, moltiplicata per 10 ArioCoin.

Se il conteggio della reaction segreta aumenta di uno, l'autore riceve 10 ArioCoin; un aumento di più occorrenze accredita 10 ArioCoin per ciascuna. Se la reaction viene rimossa, la differenza è negativa e il saldo viene stornato di 10 ArioCoin per ciascuna occorrenza rimossa. Le reaction diverse dal segreto del giorno non cambiano il saldo.

Un update è associato a un identificativo Telegram e viene deduplicato per gruppo: la riconsegna dello stesso update non applica due volte la variazione. Anche un update che non comporta una variazione viene segnato come elaborato. Una modifica valida registra una transazione `reaction` con importo positivo o negativo, giorno locale, riferimento al messaggio e chiave dell'evento. Il partecipante che ha aggiunto la reaction non viene usato per attribuire il punto: il beneficiario è l'autore del messaggio.

Sono inoltre ignorati gli update fuori stagione, quelli anteriori all'avvio del gruppo e quelli relativi a messaggi inviati prima dell'avvio. Gli update reaction non sono retroattivi: se Telegram non consegna un aggiornamento o il messaggio non è conosciuto, il motore non può ricostruire la variazione.

## Saldi e transazioni

SQLite conserva i saldi correnti degli utenti e una registrazione contabile degli eventi che li modificano. I tipi di transazione rilevanti sono:

- `reaction`: accredito o storno per una modifica della reaction segreta;
- `transfer_out`: addebito al mittente di un trasferimento;
- `transfer_in`: accredito al destinatario;
- `robbery_out` e `robbery_in`: rispettivamente addebito e accredito degli ArioCoin persi o rubati in una sfida `/ruba`.
- `sisal_out` e `sisal_in`: addebito della puntata e accredito dell'eventuale premio Sisal;
- `sisal_daily_distribution`: quota del montepremi giornaliero redistribuita al partecipante.

Gli accrediti e gli storni reaction modificano il saldo dell'autore del messaggio. Gli storni vengono applicati anche se nel frattempo l'utente ha speso le monete: il saldo può quindi diminuire anche per effetto di una reaction rimossa. Il trasferimento controlla il saldo disponibile al momento dell'operazione e non consente al mittente di inviare più monete di quelle possedute; la sfida controlla prima dei tiri i fondi necessari per coprire le perdite massime. Le puntate Sisal e i premi incidono immediatamente sui saldi; la redistribuzione giornaliera accredita l'intero totale delle puntate senza modificare la classifica reaction. L'ID dell'update Telegram rende sia i trasferimenti sia le sfide e le puntate idempotenti in caso di rielaborazione dello stesso comando.

Per un nuovo utente, il saldo iniziale di 50 viene assegnato alla prima registrazione nel gruppo, non all'invio di `/start` in quanto tale. I saldi degli utenti già presenti in un database migrato vengono invece conservati. Il saldo corrente tiene conto di accrediti, storni, trasferimenti e sfide e costituisce la base per la classifica generale e per il vincitore finale.

## Classifica giornaliera e chiusura a mezzanotte

La classifica giornaliera misura le ArioCoin nette ottenute tramite reaction in quel giorno. Non è calcolata dalla data di invio dei messaggi: usa il giorno locale registrato sulla transazione reaction. Di conseguenza, una reaction ricevuta oggi su un messaggio scritto ieri è contabilizzata per oggi.

Per ciascun utente il motore somma gli importi delle transazioni `reaction` del gruppo e del giorno. I trasferimenti sono esclusi. La classifica include soltanto chi ha un totale netto positivo; un totale pari a zero o negativo non compare. L'ordine è per monete guadagnate decrescenti, con ordinamento stabile per nome visualizzato e ID utente in caso di parità.

Alle 00:00 del fuso configurato il job giornaliero redistribuisce prima il montepremi Sisal, poi chiude il giorno appena terminato e invia al gruppo la classifica oppure il messaggio che indica che nessuno ha ottenuto punti. La chiusura salva una fotografia JSON della classifica in `daily_closures`; se lo stesso giorno viene chiuso una seconda volta, viene restituita la fotografia già salvata e la redistribuzione non viene ripetuta. I gruppi non avviati e i giorni precedenti all'avvio non vengono pubblicati.

Una consegna reaction tardiva può essere elaborata dopo la chiusura, purché l'ora dell'evento Telegram rientri ancora nella stagione e dopo l'avvio. In quel caso può aggiornare il saldo e le transazioni, ma non modifica la fotografia giornaliera già chiusa; una nuova puntata Sisal con data di quella giornata viene invece rifiutata per non alterare un montepremi già distribuito. La classifica pubblicata rappresenta quindi lo stato contabilizzato al momento della chiusura, non necessariamente eventuali update reaction arrivati successivamente.

## Riavvio e recupero delle chiusure

Quando l'applicazione parte, il callback di inizializzazione cerca i giorni non ancora chiusi per ciascun gruppo avviato. Recupera i giorni compresi tra l'inizio del tracciamento del gruppo (mai prima del giorno di avvio) e il giorno precedente a quello corrente, senza chiudere il giorno ancora in corso, e pubblica le classifiche recuperate. Il recupero si ferma al 24 dicembre.

Le chiusure sono persistenti e idempotenti: un giorno già presente in `daily_closures` non viene ricalcolato come una nuova chiusura mancante. L'invio dei messaggi Telegram, però, è un'operazione esterna separata dalla scrittura SQLite: se il salvataggio riesce ma Telegram rifiuta o non completa l'invio, la fotografia resta chiusa e il recupero non garantisce di ripubblicare quell'annuncio.

## Fine della stagione e risultato finale

Il 24 dicembre è l'ultimo giorno di gioco. Al job delle 00:00 del 25 dicembre, il bot prima chiude e pubblica la classifica del 24 e poi finalizza la partita. Il risultato finale ordina tutti gli utenti registrati per saldo corrente, salva una fotografia persistente e determina il saldo più alto. Se più utenti condividono il saldo massimo, vengono annunciati come vincitori ex aequo; se non ci sono partecipanti registrati, il bot annuncia che il gioco è terminato senza partecipanti.

Anche il recupero all'avvio, se effettuato dal 25 dicembre in poi, chiude le giornate mancanti prima di finalizzare e pubblicare il risultato. Il risultato salvato non viene ricalcolato se la finalizzazione viene richiesta nuovamente, ma l'invio dell'annuncio non è deduplicato: un riavvio o un successivo job giornaliero dopo la scadenza può pubblicarlo di nuovo. Un update reaction tardivo con data evento precedente alla scadenza può tuttavia essere ricevuto dopo la finalizzazione: può cambiare il saldo corrente, ma non la fotografia del risultato già salvato e annunciato. Analogamente, dopo la scadenza i trasferimenti e le sfide non sono più accettati perché usano l'ora corrente del comando.

## Dati persistenti e requisiti Telegram

Il database SQLite mantiene, per ciascun gruppo, gli utenti e i saldi, lo stato di attivazione Sisal, i metadati dei messaggi, le reaction segrete e gli indizi giornalieri, gli identificativi degli update elaborati, le transazioni, le puntate Sisal e i relativi numeri, i risultati e i dadi delle sfide, le chiusure giornaliere e il risultato finale. Sisal resta disattivato per i gruppi esistenti dopo la migrazione. I messaggi e i relativi contenuti non sono archiviati.

Per ricevere i messaggi del gruppo è necessario disattivare la modalità privacy del bot in BotFather. Per ricevere gli update reaction Telegram richiede che il bot disponga dei privilegi necessari nel gruppo e che l'aggiornamento sia incluso tra quelli richiesti dal polling. ArioBot richiede tutti i tipi di update Telegram. Gli update non consegnati, i messaggi precedenti all'avvio e i messaggi non registrati non possono essere ricostruiti dal database.

Configurazione rilevante:

- `TELEGRAM_BOT_TOKEN`: token richiesto per avviare il bot;
- `ARIOBOT_DATABASE`: percorso del database SQLite, predefinito `ariobot.sqlite3`;
- `ARIOBOT_TIMEZONE`: fuso orario usato per giorni, stagione e job, predefinito `Europe/Rome`;
- `ARIOBOT_GAME_YEAR`: anno della stagione; se omesso viene usato l'anno corrente nel fuso configurato.

Con Docker Compose il file SQLite è conservato nel volume `ariobot-data`. Eliminare esplicitamente il volume elimina anche i dati persistenti della partita.
