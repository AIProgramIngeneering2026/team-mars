from mars.tools import BriefSummaryTool, TimelineDigestTool


def test_run_with_valid_transcript_returns_non_empty_points_result():
    transcript = [{"startMs": 0, "text": "Основной тезис."}]

    result = BriefSummaryTool().run(transcript)

    assert result == {"points": ["Основной тезис."]}


def test_run_with_repeated_sentences_returns_unique_points():
    transcript = [
        {"startMs": 0, "text": "Повторяющийся тезис."},
        {"startMs": 1000, "text": "Повторяющийся тезис. Новый тезис."},
    ]

    result = BriefSummaryTool().run(transcript)

    assert result == {"points": ["Повторяющийся тезис.", "Новый тезис."]}


def test_run_with_more_than_five_sentences_returns_only_five_points():
    transcript = [{
        "startMs": 0,
        "text": "Первый. Второй. Третий. Четвёртый. Пятый. Шестой.",
    }]

    result = BriefSummaryTool().run(transcript)

    assert result == {"points": ["Первый.", "Второй.", "Третий.", "Четвёртый.", "Пятый."]}


def test_run_with_multiple_sentences_in_one_segment_splits_points():
    transcript = [{
        "startMs": 0,
        "text": "Первый тезис. Второй тезис! Третий тезис?",
    }]

    result = BriefSummaryTool().run(transcript)

    assert result == {
        "points": ["Первый тезис.", "Второй тезис!", "Третий тезис?"],
    }


def test_run_with_valid_transcript_returns_segments_result():
    transcript = [{"startMs": 0, "text": "Тезис отрезка."}]

    result = TimelineDigestTool().run(transcript)

    assert result == {"segments": [{"startMs": 0, "points": ["Тезис отрезка."]}]}


def test_run_with_segments_in_same_minute_groups_points_from_first_timestamp():
    transcript = [
        {"startMs": 1000, "text": "Первый тезис. Второй тезис!"},
        {"startMs": 59000, "text": "Третий тезис?"},
    ]

    result = TimelineDigestTool().run(transcript)

    assert result == {
        "segments": [{
            "startMs": 1000,
            "points": ["Первый тезис.", "Второй тезис!", "Третий тезис?"],
        }],
    }


def test_run_with_multiple_minutes_returns_separate_segments():
    transcript = [
        {"startMs": 0, "text": "Первая минута."},
        {"startMs": 60000, "text": "Вторая минута."},
        {"startMs": 120000, "text": "Третья минута."},
    ]

    result = TimelineDigestTool().run(transcript)

    assert result == {
        "segments": [
            {"startMs": 0, "points": ["Первая минута."]},
            {"startMs": 60000, "points": ["Вторая минута."]},
            {"startMs": 120000, "points": ["Третья минута."]},
        ],
    }
