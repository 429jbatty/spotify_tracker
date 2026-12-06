"""Project the actual Nude request/response trace without repeating matching policy."""

import hashlib
from urllib.parse import urlsplit

from backend.app.clients import musicbrainz as mb
from backend.app.services.metadata.reference import reference_from_release


def pick(row, keys):
    """Select existing fields without fabricating values for omitted API properties.

    Args:
        row: Decoded real response object.
        keys: Field names useful to the displayed request/response excerpt.
    """
    return {key: row[key] for key in keys if key in row}


def nude_trace(example, records):
    """Join observed client requests to their exact captured response bodies.

    Args:
        example: Completed real Nude run, including actual committed rows and requests.
        records: Original public MusicBrainz HTTP captures used by the replay.

    Returns:
        Ordered calls with actual request parameters and decoded response excerpts.
    """
    final = example['steps'][-1]
    event = final['tables']['song_events'][0]
    group_id = event['resolution_json']['group_mbid']
    release_id = event['resolution_json']['reference_release_mbid']
    submitted = next(row for row in final['tables']['submitted_metadata'] if row['id'] == event['submitted_id'])
    inspected = {call['url'].rsplit('/', 1)[-1] for call in final['requests']
                 if '/ws/2/release/' in call['url']}
    trace = []
    for call in final['requests']:
        record = next(row for row in records if row['url'] == call['url']
                      and row.get('params', {}) == call['params']
                      and hashlib.sha256(row['body'].encode()).hexdigest() == call['response_sha256'])
        parsed = mb.musicbrainzngs.mb_parser_xml(record['body'].encode())
        path = urlsplit(call['url']).path.removeprefix('/ws/2/')
        node = {'request': {'url': call['url'], 'params': call['params']}, 'status': call['status'],
                'response_sha256': call['response_sha256']}
        if path == 'release-group':
            node.update(label='Search for the album group',
                        function_call=f"find_album_groups({submitted['artist']!r}, {submitted['release_name']!r})",
                        response={'release-group-count': parsed['release-group-count'],
                                  'release-group-list': [pick(row, ('id', 'title', 'primary-type') if row['id'] == group_id
                                                             else ('title', 'primary-type')) for row in parsed['release-group-list']]},
                        decision='The selected group is the exact In Rainbows album title and Radiohead artist; the variant titles are not selected.')
        elif path.startswith('release-group/'):
            group = parsed['release-group']
            excerpt = pick(group, ('id', 'title', 'primary-type', 'first-release-date'))
            excerpt['artist-credit'] = [{**pick(credit, ('name', 'joinphrase')),
                                         'artist': pick(credit.get('artist', {}), ('id', 'name'))}
                                        for credit in group.get('artist-credit', []) if isinstance(credit, dict)]
            node.update(label='Fetch the chosen group', function_call=f'album_group({group_id!r})',
                        response={'release-group': excerpt}, decision='This verifies the group metadata before a standard tracklist is chosen.')
        elif path == 'release':
            node.update(label='Browse the group’s official releases', function_call=f'album_releases({group_id!r})',
                        response={'release-count': parsed['release-count'],
                                  'release-list': [pick(row, ('id', 'title', 'status', 'date'))
                                                   for row in parsed['release-list'] if row['id'] in inspected]},
                        excerpt_note='Only the subsequently inspected entries are shown; the actual response contains all releases counted above.',
                        decision='The code orders candidates and fetches their full tracklists; the browse result alone is not enough.')
        elif path.startswith('release/'):
            release = parsed['release']
            reference = reference_from_release(release)
            excerpt = pick(release, ('id', 'title', 'status', 'date', 'medium-count'))
            excerpt['release-group'] = pick(release['release-group'], ('id', 'title'))
            media = []
            for medium in release.get('medium-list', []):
                item = pick(medium, ('position', 'track-count'))
                if release['id'] == release_id:
                    item['track-list'] = []
                    for track in medium.get('track-list', []):
                        if (track.get('title') or track.get('recording', {}).get('title')) == submitted['title']:
                            selected = pick(track, ('position', 'title', 'length'))
                            selected['recording'] = pick(track['recording'], ('id', 'title', 'length'))
                            item['track-list'].append(selected)
                media.append(item)
            excerpt['medium-list'] = media
            selected = release['id'] == release_id
            node.update(label='Fetch the selected standard release' if selected else 'Inspect the earlier candidate',
                        function_call=f"album_release({release['id']!r})", response={'release': excerpt},
                        reference_usable=reference is not None,
                        excerpt_note='For the selected release, only Nude is shown from the complete ten-track response.',
                        decision=('Accepted: complete standard list; Nude’s recording and position come from this response.' if selected
                                  else 'Not selected: the current validator rejects one declared medium numbered 2 instead of 1.'))
            if selected:
                assert reference is not None, 'The recorded selected reference must still pass the actual validator'
        trace.append(node)
    return trace
