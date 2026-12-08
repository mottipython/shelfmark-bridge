# shelfmark-bridge

Lets [BookOrbit](https://github.com/bookorbit/bookorbit) search and download through
[Shelfmark](https://github.com/calibrain/shelfmark), so Anna's Archive and Libgen results show up
in BookOrbit's Book Requests next to torrent results, and BookOrbit stays the only place you use.

BookOrbit sees two things on one port (8085):

- **A Newznab indexer.** Searches go to Shelfmark's release search.
- **A SABnzbd download client.** Grabbing a result queues it in Shelfmark. Shelfmark's destination
  is set to `INCOMING_DIR`. When a grab finishes, the bridge moves the file to `COMPLETE_DIR/<job>/`
  and reports the job as complete, and BookOrbit imports it.

Downloads started in Shelfmark's own page are not BookOrbit's. If `DOCK_DIR` is set, the bridge
moves those on to it (point it at BookOrbit's Book Dock), so Shelfmark's page keeps working.

The "NZB" BookOrbit downloads is a stub that only carries the Shelfmark release id.
Standard library Python, no dependencies.

## Setup

1. Set Shelfmark's download destination (`INGEST_DIR`) to the incoming folder.
2. Put a random API key (16+ characters) in `/config/apikey`:
   `openssl rand -hex 24 > config/apikey`.
3. Run the container on the same Docker network as Shelfmark and BookOrbit, with the shared
   `/data` mount:

   ```yaml
   shelfmark-bridge:
     build: .
     user: "1000:1000"
     read_only: true
     cap_drop: [ALL]
     environment:
       SHELFMARK_URL: http://shelfmark:8084
       DOCK_DIR: /data/media/books/ebooks
       PUBLIC_URL: http://shelfmark-bridge:8085
       INCOMING_DIR: /data/media/books/bridge-incoming
       COMPLETE_DIR: /data/media/books/bridge-complete
     volumes:
       - ./config/shelfmark-bridge:/config
       - /path/to/data:/data
   ```

4. In BookOrbit:
   - Add a **Newznab** request indexer: URL `http://shelfmark-bridge:8085`, API key from step 2,
     ebook category `7020`, allow private address.
   - Add a **SABnzbd** download client: same URL, API key in the password field, category
     `books`, allow private address, and a path mapping from `COMPLETE_DIR` to wherever BookOrbit
     sees that folder.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `SHELFMARK_URL` | `http://shelfmark:8084` | Shelfmark base URL |
| `SHELFMARK_USER_ID` | empty | Queue downloads for this Shelfmark user (needs Shelfmark login turned on) |
| `DOCK_DIR` | empty | Where Shelfmark's own downloads are passed on to |
| `PUBLIC_URL` | `http://shelfmark-bridge:8085` | URL BookOrbit uses to fetch the stub NZBs |
| `INCOMING_DIR` | `/data/media/books/bridge-incoming` | That user's Shelfmark destination |
| `COMPLETE_DIR` | `/data/media/books/bridge-complete` | Where finished jobs are handed to BookOrbit |
| `STATE_FILE` | `/config/state.json` | Jobs and cached search results |
| `API_KEY_FILE` | `/config/apikey` | Shared secret for both sides |
| `CATEGORY` | `books` | SABnzbd category reported to BookOrbit |

## Limits

- It relies on Shelfmark's and BookOrbit's current HTTP APIs, which neither project calls stable.
- BookOrbit gives each indexer 20 seconds for all its queries together, so the bridge answers
  within 8. A slow Shelfmark search keeps running in the background and is cached for 30 minutes,
  so the first search can come back empty and the next one gets the results. Turn on BookOrbit's
  automatic re-search so this happens without you.
- Results have no seeders, so BookOrbit scores them at most 77 (83 with a preferred format).
  Set the automatic-grab minimum to 75 or lower if you want them grabbed unattended.
- Shelfmark keeps its queue in memory. If it restarts mid-download, the job fails after 30 minutes.

## Tests

```
python -I -m unittest discover -s tests -v
```

The tests run a fake Shelfmark and walk through search, grab, progress, completion and delete,
plus fuzz tests for the upload parsers.
