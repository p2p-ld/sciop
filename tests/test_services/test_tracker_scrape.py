import hashlib
import random
from datetime import UTC, datetime, timedelta
from itertools import count
from math import ceil, floor

import bencode_rs
import pytest
from pytest_httpx import HTTPXMock
from sqlmodel import select

from sciop import get_config
from sciop.exceptions import ScrapeErrorType
from sciop.models import TorrentFile, TorrentTrackerLink
from sciop.services.tracker_scrape import (
    HTTPTrackerClient,
    ScrapeResponse,
    UDPTrackerClient,
    gather_scrapable_torrents,
    scrape_http_tracker,
    scrape_torrent_stats,
)
from sciop.testing.fixtures.tracker import MockTrackerProtocol


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.asyncio(loop_scope="module")
async def test_scrape_tracker(tracker, version):
    """
    We can correctly scrape data for a torrent
    :param tracker:
    :return:
    """
    transport, proto, port = tracker
    proto: MockTrackerProtocol
    numbers = random.sample(range(1, 1000), 10)
    if version == "v1":
        hashes = [hashlib.sha1(str(i).encode("ascii")).hexdigest() for i in numbers]
    else:
        hashes = [hashlib.sha256(str(i).encode("ascii")).hexdigest() for i in numbers]

    client = await UDPTrackerClient.from_url(f"udp://localhost:{port}")
    result = await client.scrape(hashes)
    assert await client.connection_id in proto.connids

    for hash, stats in result.responses.items():
        assert proto.stats[hash[0:40]]["seeders"] == stats.seeders
        assert proto.stats[hash[0:40]]["leechers"] == stats.leechers
        assert proto.stats[hash[0:40]]["completed"] == stats.completed


@pytest.mark.asyncio(loop_scope="module")
async def test_scrape_pagination(tracker):
    """
    Split tracker requests into batches of 70, reusing connection ID
    """
    transport, proto, port = tracker
    n_hashes = 300
    numbers = random.sample(range(1, 1000), n_hashes)
    hashes = [hashlib.sha1(str(i).encode("ascii")).hexdigest() for i in numbers]

    client = await UDPTrackerClient.from_url(f"udp://localhost:{port}")
    result = await client.scrape(hashes)

    assert len(proto.batches) == ceil(len(numbers) / 70)
    for i in range(floor(len(numbers) / 70)):
        assert len(proto.batches[i]["infohashes"]) == 70
    assert len(proto.batches[-1]["infohashes"]) == len(numbers) % 70

    all_hashes = []
    for batch in proto.batches:
        all_hashes.extend(batch["infohashes"])
    assert all_hashes == hashes

    tids = {batch["transaction_id"] for batch in proto.batches}
    cids = {batch["connection_id"] for batch in proto.batches}
    assert len(tids) == 1
    assert len(cids) == 1

    assert len(proto.connids) == 1


@pytest.mark.asyncio(loop_scope="module")
async def test_scrape_autoid(tracker):
    """
    Automatically refresh connection and transaction IDs on expiration
    """
    transport, proto, port = tracker

    client = await UDPTrackerClient.from_url(f"udp://localhost:{port}")

    # get one first batch
    numbers = random.sample(range(1, 1000), 140)
    hashes = [hashlib.sha1(str(i).encode("ascii")).hexdigest() for i in numbers[0:70]]
    result = await client.scrape(hashes)

    # expire connection id
    client._connection_id_created = datetime.now() - timedelta(hours=1)

    # request another batch
    hashes = [hashlib.sha1(str(i).encode("ascii")).hexdigest() for i in numbers[70:]]
    result2 = await client.scrape(hashes)

    assert len(proto.connids) == 2


def test_gather_scrapable_torrents(torrentfile, upload, dataset, session):
    """
    We should update only torrents that we haven't scraped recently,
    and whose trackers aren't unresponsive
    """

    recent = "udp://scraped.recently"
    unresponsive = "udp://un.responsive"
    extra = "udp://ex.tra"
    not_recent = "udp://not.recent"

    ds = dataset()

    torrent: TorrentFile = torrentfile(extra_trackers=[recent, unresponsive, extra, not_recent])
    v1_only = torrentfile(v2_infohash=None, extra_trackers=[extra])

    # make uploads that are approved so they don't get filtered
    ul1 = upload(dataset_=ds, torrentfile_=torrent, is_approved=True, is_removed=False)
    ul2 = upload(dataset_=ds, torrentfile_=v1_only, is_approved=True, is_removed=False)

    torrent.tracker_links_map[recent].last_scraped_at = datetime.now(UTC)
    torrent.tracker_links_map[unresponsive].tracker.next_scrape_after = datetime.now(
        UTC
    ) + timedelta(minutes=30)
    torrent.tracker_links_map[not_recent].last_scraped_at = datetime.now(UTC) - timedelta(weeks=1)

    session.add(torrent)
    session.commit()

    scrapable = gather_scrapable_torrents()
    assert recent not in scrapable
    assert unresponsive not in scrapable
    assert len(scrapable[extra]) == 2
    assert len(scrapable[not_recent]) == 1
    assert not any([k.startswith("wss") for k in scrapable])


def test_no_gather_removed_torrents(torrentfile, upload, dataset, session, admin_user):
    """
    We should not try and scrape removed torrents
    """
    tracker = "udp://example.com"
    ds = dataset()
    tf1 = torrentfile(extra_trackers=[tracker])
    tf2 = torrentfile(extra_trackers=[tracker])

    ul1 = upload(dataset_=ds, torrentfile_=tf1, is_approved=True, is_removed=False)
    ul2 = upload(dataset_=ds, torrentfile_=tf2, is_approved=True, is_removed=False)
    ul1_infohash = ul1.torrent.v1_infohash
    ul2_infohash = ul2.torrent.v1_infohash

    gathered_1 = gather_scrapable_torrents()

    ul1.remove(account=admin_user, session=session)

    gathered_2 = gather_scrapable_torrents()

    assert len(gathered_1[tracker]) == 2
    assert ul1_infohash in gathered_1[tracker]
    assert ul2_infohash in gathered_1[tracker]
    assert len(gathered_2[tracker]) == 1
    assert ul1_infohash not in gathered_2[tracker]
    assert ul2_infohash in gathered_2[tracker]


def test_gather_clear_backoff(torrentfile, upload, dataset, session, admin_user):
    """
    Resetting the backoff of a tracker allows it to be scraped again immediately
    """
    unresponsive = "udp://un.responsive"
    ds = dataset()
    torrent: TorrentFile = torrentfile(extra_trackers=[unresponsive])
    upload(dataset_=ds, torrentfile_=torrent, is_approved=True, is_removed=False)

    tracker = torrent.tracker_links_map[unresponsive].tracker
    tracker.n_errors = 10
    tracker.error_type = ScrapeErrorType.dns
    tracker.next_scrape_after = datetime.now(UTC) + timedelta(days=30)

    session.add(torrent)
    session.add(tracker)
    session.commit()

    scrapable = gather_scrapable_torrents()
    assert tracker.announce_url not in scrapable

    tracker.clear_backoff()
    session.commit()

    scrapable = gather_scrapable_torrents()
    assert tracker.announce_url in scrapable


@pytest.mark.asyncio
async def test_scrape_torrent_stats(
    torrentfile, dataset, upload, session, unused_udp_port_factory, tracker_factory, httpx_mock
):
    ports = [unused_udp_port_factory(), unused_udp_port_factory()]
    trackers = [
        f"udp://localhost:{ports[0]}",
        f"udp://localhost:{ports[1]}",
        "https://example.com/announce.php",
        "https://error.example.com/announce.php",
    ]
    a: TorrentFile = torrentfile(announce_urls=trackers)
    b: TorrentFile = torrentfile(announce_urls=trackers)
    c: TorrentFile = torrentfile(announce_urls=trackers)

    ds = dataset()
    upload(dataset_=ds, torrentfile_=a, is_approved=True, is_removed=False)
    upload(dataset_=ds, torrentfile_=b, is_approved=True, is_removed=False)
    upload(dataset_=ds, torrentfile_=c, is_approved=True, is_removed=False)

    ta, _ = tracker_factory(port=ports[0])
    tb, _ = tracker_factory(port=ports[1])
    counter = count()
    expected_http = {
        "files": {
            bytes.fromhex(t.v1_infohash): {
                b"complete": next(counter),
                b"downloaded": next(counter),
                b"incomplete": next(counter),
            }
            for t in (a, b, c)
        }
    }
    client = HTTPTrackerClient(url=trackers[-2])
    httpx_mock.add_response(
        url=client.make_scrape_url([t.v1_infohash for t in (a, b, c)]),
        content=bencode_rs.bencode(expected_http),
    )

    err_client = HTTPTrackerClient(url=trackers[-1])
    httpx_mock.add_response(
        url=err_client.make_scrape_url([t.v1_infohash for t in (a, b, c)]),
        content=b"",
        status_code=404,
    )

    async with (
        ta as (ta_transport, ta_proto),
        tb as (tb_transport, tb_proto),
    ):
        await scrape_torrent_stats()

    links = session.exec(select(TorrentTrackerLink)).all()
    for link in links:
        if link.tracker.announce_url == trackers[0]:
            assert ta_proto.stats[link.torrent.v1_infohash[0:40]]["seeders"] == link.seeders
            assert ta_proto.stats[link.torrent.v1_infohash[0:40]]["leechers"] == link.leechers
            assert ta_proto.stats[link.torrent.v1_infohash[0:40]]["completed"] == link.completed
        elif link.tracker.announce_url == trackers[1]:
            assert tb_proto.stats[link.torrent.v1_infohash[0:40]]["seeders"] == link.seeders
            assert tb_proto.stats[link.torrent.v1_infohash[0:40]]["leechers"] == link.leechers
            assert tb_proto.stats[link.torrent.v1_infohash[0:40]]["completed"] == link.completed
        elif link.tracker.announce_url == trackers[-2]:
            t_expected = expected_http["files"][bytes.fromhex(link.torrent.v1_infohash[0:40])]
            assert t_expected[b"complete"] == link.seeders
            assert t_expected[b"incomplete"] == link.leechers
            assert t_expected[b"downloaded"] == link.completed
        else:
            assert all([item is None for item in (link.seeders, link.leechers, link.completed)])
            assert link.tracker.n_errors == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tracker",
    [
        "https://academictorrents.com/announce.php",
    ],
)
async def test_scrape_http_tracker_single(tracker, monkeypatch, httpx_mock: HTTPXMock):
    """
    When an HTTP tracker doesn't return all the infohashes results for us,
    and we have configured ourselves to do so,
    we should request each infohash individually
    """
    config = get_config()

    monkeypatch.setattr(
        config.services.tracker_scraping,
        "http_tracker_single_only",
        ["https://academictorrents.com/announce.php"],
    )
    monkeypatch.setattr(
        config.services.tracker_scraping,
        "http_tracker_scrape_all",
        [],
    )

    # mock responses
    httpx_mock.add_response(
        url="https://academictorrents.com/scrape.php?info_hash=%0A%24m%40%B8%F8%295%83%F9T%A7.%A5%89%80%ED%D1%1E%F4"
        "&info_hash=%BA%05%19%990%1B%10%9E%AB7%D1o%02%7B%3FI%AD%E2%DE%13"
        "&info_hash=K%A6%81%15%88v%D89%97%3B%A9%93%14%B7%F2%8F%F3V%BB%F1",
        content=b"d5:filesd20:K\xa6\x81\x15\x88v\xd89\x97;\xa9\x93\x14\xb7\xf2\x8f\xf3V\xbb\xf1d8:completei40e10:downloadedi58e10:incompletei1eeee",
    )
    httpx_mock.add_response(
        url="https://academictorrents.com/scrape.php?info_hash=%0A%24m%40%B8%F8%295%83%F9T%A7.%A5%89%80%ED%D1%1E%F4",
        content=b"d5:filesd20:\n$m@\xb8\xf8)5\x83\xf9T\xa7.\xa5\x89\x80\xed\xd1\x1e\xf4d8:completei31e10:downloadedi39e10:incompletei2eeee",
    )
    httpx_mock.add_response(
        url="https://academictorrents.com/scrape.php?info_hash=K%A6%81%15%88v%D89%97%3B%A9%93%14%B7%F2%8F%F3V%BB%F1",
        content=b"d5:filesd20:K\xa6\x81\x15\x88v\xd89\x97;\xa9\x93\x14\xb7\xf2\x8f\xf3V\xbb\xf1d8:completei40e10:downloadedi58e10:incompletei1eeee",
    )
    httpx_mock.add_response(
        url="https://academictorrents.com/scrape.php?info_hash=%BA%05%19%990%1B%10%9E%AB7%D1o%02%7B%3FI%AD%E2%DE%13",
        content=b"d5:filesd20:\xba\x05\x19\x990\x1b\x10\x9e\xab7\xd1o\x02{?I\xad\xe2\xde\x13d8:completei31e10:downloadedi205e10:incompletei22eeee",
    )

    infohashes = [
        "0a246d40b8f8293583f954a72ea58980edd11ef4",
        "ba051999301b109eab37d16f027b3f49ade2de13",
        "4ba681158876d839973ba99314b7f28ff356bbf1",
    ]
    res = await scrape_http_tracker(tracker, infohashes)
    assert len(res.errors) == 0
    assert len(res.responses) == 3
    for ih, response in res.responses.items():
        assert ih in infohashes
        assert response.seeders > 0
        assert response.completed > 0
        assert response.announce_url == tracker


async def test_scrape_http_tracker_all(monkeypatch, httpx_mock: HTTPXMock):
    """
    We can scrape trackers who only return multiple infohashes by scraping all data they have
    :param monkeypatch:
    :param httpx_mock:
    :return:
    """
    config = get_config()

    tracker = "https://academictorrents.com/announce.php"
    monkeypatch.setattr(
        config.services.tracker_scraping,
        "http_tracker_single_only",
        [],
    )
    monkeypatch.setattr(
        config.services.tracker_scraping,
        "http_tracker_scrape_all",
        [tracker],
    )

    httpx_mock.add_response(
        url="https://academictorrents.com/scrape.php",
        content=b"d5:filesd20:\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00d8:completei0e10:downloadedi0e10:incompletei0ee20:\x19V\xfbU\xa8S\xaa\xf0U\x8a \xf7Z\xdf\xcbe\x15K|jd8:completei6e10:downloadedi13e10:incompletei6ee20:\xb8\x1c\x1b\xe4\xf0\xb7\xecb.\xc9\xcb\xde%Q\xaa\xf1T}\xc3<d8:completei3e10:downloadedi1e10:incompletei4eeee",  # noqa: E501
    )
    infohashes = [
        "b81c1be4f0b7ec622ec9cbde2551aaf1547dc33c",
        "1956fb55a853aaf0558a20f75adfcb65154b7c6a",
    ]
    res = await scrape_http_tracker(tracker, infohashes)
    assert len(res.errors) == 0
    assert len(res.responses) == 2
    assert res.responses[infohashes[0]] == ScrapeResponse(
        infohash=infohashes[0], announce_url=tracker, seeders=3, completed=1, leechers=4
    )
    assert res.responses[infohashes[1]] == ScrapeResponse(
        infohash=infohashes[1], announce_url=tracker, seeders=6, completed=13, leechers=6
    )


@pytest.mark.parametrize("infohashes", [["0" * 40], ["0" * 40, "1" * 40]])
async def test_empty_responses_are_errors(httpx_mock: HTTPXMock, infohashes):
    """
    Empty responses should be treated as errors,
    this causes us to exponentially back off making requests to them
    """
    httpx_mock.add_response(content=bencode_rs.bencode({b"files": {}}), is_reusable=True)
    res = await scrape_http_tracker("http://example.com/announce", infohashes)

    assert len(res.errors) == 1
    assert res.errors[0].type == "no_response"


async def test_empty_tracker_scrape_response_dont_crash(session):
    """
    Regression - https://codeberg.org/Safeguarding/sciop/pulls/512

    empty tracker scrape results don't crash the tracker scrape service
    with a failed query compilation.
    """
    results = await scrape_torrent_stats()
    assert not results
