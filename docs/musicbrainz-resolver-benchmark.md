# Historical MusicBrainz resolver benchmark

Before the listening-model cutover, the mocked benchmark compared two older
manual album lookup algorithms. It reported release-group selection accuracy,
confidence-based auto-apply decisions and provider wrapper calls per fixture.
Those measurements describe the resolver at commit `8ecf3d3`.

The current tests exercise recording and album identity, reference selection,
bounded requests and cross-release position evidence through the listening
workflow. [Current MusicBrainz matching](musicbrainz.md#listening-matching) ·
[Testing coverage](testing.md#coverage-map)
