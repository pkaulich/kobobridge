"""What the bridge does with highlights and annotations, checked.

The README tells a reader of ebooks that highlights and annotations are not carried. These are
the two facts that sentence rests on: the highlight service the device is told about is the
bridge, which keeps nothing sent to it, and the
only things kept from what the reader pushes are the reading position, the read status and the
reading statistics.
"""

from conftest import loads


def test_the_highlight_service_is_the_bridge_and_keeps_nothing(client, kobo_url):
    """Named as the device's highlight service so the device stops asking the store, which
    refuses this bridge's token and turns every sync into a failure. Nothing is kept."""
    resources = loads(client.get(kobo_url("/v1/initialization")))["Resources"]
    # The device keeps only scheme and host of this address, so the services live at the root.
    assert resources["reading_services_host"] == resources["image_host"], "the bridge root"
    assert "/kobo/" not in resources["reading_services_host"]
    leaked = [
        name for name, value in resources.items()
        if isinstance(value, str) and "readingservices.kobo.com" in value
    ]
    assert leaked == []

    url = "/api/v3/content/some-uuid/annotations"
    assert loads(client.get(url)) == {"annotations": [], "nextPageOffsetToken": None}
    sent = {"updatedAnnotations": [{"id": "a1", "highlightedText": "a sentence"}],
            "deletedAnnotationIds": []}
    assert client.patch(url, json=sent).status_code == 204
    assert loads(client.get(url))["annotations"] == [], "what was sent is not kept"
    changed = client.post("/api/v3/content/checkforchanges",
                          json=[{"contentId": "some-uuid", "etag": "x"}])
    assert loads(changed) == []
    # The notebook backup lists nothing and accepts nothing.
    assert loads(client.get("/api/UserStorage/Metadata")) == []
    assert client.put("/api/UserStorage/Metadata/nb1", json={"Name": "x"}).status_code in (404, 405)
    # The per book address on the store host is still not served.
    assert client.get(kobo_url("/v1/library/some-uuid/annotations")).status_code == 404


def test_only_position_status_and_statistics_are_kept(client, kobo_url):
    """Anything else the reader pushes with its reading state is dropped, not stored."""
    book_uuid = loads(client.get(kobo_url("/v1/library/sync")))[0]["NewEntitlement"][
        "BookEntitlement"
    ]["Id"]
    url = kobo_url("/v1/library/{0}/state".format(book_uuid))
    client.put(
        url,
        json={
            "ReadingStates": [
                {
                    "CurrentBookmark": {"ProgressPercent": 42},
                    "Annotations": [{"Text": "a highlighted sentence"}],
                }
            ]
        },
    )
    stored = loads(client.get(url))[0]
    assert stored["CurrentBookmark"]["ProgressPercent"] == 42
    assert set(stored) == {
        "EntitlementId",
        "Created",
        "LastModified",
        "PriorityTimestamp",
        "StatusInfo",
        "Statistics",
        "CurrentBookmark",
    }
