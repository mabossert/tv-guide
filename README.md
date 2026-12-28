# tv-guide

Builds one XMLTV programme guide for a personal channel list from free public guides, every 6 hours.

- `build_guide.py` downloads the source guides, keeps the wanted channels and corrects sources whose clock is off.
- `guide_map.json` lists the sources and which source channel each guide ID uses.
- Channels with no published listings get a labelled "no schedule" entry saying what kind of channel they are.
- The finished `guide.xml` is on the [`guide`](../../tree/guide) branch, which only ever holds the latest version.

Listings belong to their respective sources, named in `guide_map.json`. There are no streams here.
If you run one of those sources and want it left out, please open an issue.
