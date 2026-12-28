# tv-guide

Builds one XMLTV programme guide for a personal channel list from free public guides, every 6 hours.

- `build_guide.py` downloads the source guides, keeps the wanted channels and corrects sources whose clock is off.
- `guide_map.json` lists the sources and which source channel each guide ID uses.
- Channels with no published listings get a labelled "no schedule" entry saying what kind of channel they are.
- The finished `guide.xml` is on the [`guide`](../../tree/guide) branch, which only ever holds the latest version.

Listings belong to their respective sources, named in `guide_map.json`. There are no streams here.
If you run one of those sources and want it left out, please open an issue.

## New channels

Before each build, `discover.py` compares the playlist with `guide_map.json`. For a channel it doesn't know, it looks
for a guide with exactly the same name among the sources for that part of the world, and saves the result in
`auto_map.json`. If there is none, the channel gets a "no schedule" label, and the search is repeated every month.
Channels that left the playlist are left out of the guide.
