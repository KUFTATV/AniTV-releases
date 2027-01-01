# AniTV data

Anime ID mapping and title list for a personal TV app, rebuilt every week by GitHub Actions. Data only: no app, no
streams, no links to any.

| File | Content |
|---|---|
| `data/anime-mapping.tsv.gzip` | AniList id → Kitsu id, IMDb id, TVDB season and episode offset |
| `data/anime-titles.tsv.gzip` | AniList id, format, year, score, title and synonyms, for search |
| `data/mapping-meta.json` | build time, entry counts and SHA-256 of both files |

The file formats are described at the top of `tools/mapping/build_mapping.py`. `tools/mapping/overrides.json` holds
corrections made by hand.

## Sources

- [manami-project/anime-offline-database](https://github.com/manami-project/anime-offline-database) (archived in July
  2026), under the [Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/)
- [Fribb/anime-lists](https://github.com/Fribb/anime-lists)
- [AniList](https://anilist.co), for titles newer than the two above
- [Kitsu](https://kitsu.app), to check the corrections

The files in `data/` are derived from anime-offline-database and are available under the same Open Database License 1.0.
