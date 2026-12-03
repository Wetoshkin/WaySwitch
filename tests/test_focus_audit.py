from tools.focus_audit import classify_focus


def test_activation_between_samples_invalidates_same_pid_focus():
    assert classify_focus((1, 123), (2, 123), True, True) == "window-changed"


def test_old_field_from_another_application_is_visible_as_mismatch():
    assert classify_focus((3, 123), (3, 123), True, False) == "different-pid"


def test_focus_without_verified_field_is_reported_as_pending():
    assert classify_focus((3, 123), (3, 123), False, False) == "no-field"
    assert classify_focus((3, 123), (3, 123), True, True) == "matching-pid"
