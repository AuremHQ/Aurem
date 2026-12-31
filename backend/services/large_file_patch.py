def apply_search_replace(original, old_snippet, new_snippet):
    """Apply a search-replace patch to a large file's text.

    This is patch-mode for large files so Ora does not rewrite/truncate them
    (integrity_guard:byte_count bug). Only the exact anchor region is replaced;
    all surrounding bytes are preserved.

    Args:
        original: The full original text of the file.
        old_snippet: The exact text to find (the "anchor").
        new_snippet: The replacement text.

    Returns:
        The patched text with exactly one occurrence of old_snippet replaced by
        new_snippet.

    Raises:
        ValueError: If the anchor is not found or appears more than once.
    """
    if not isinstance(original, str):
        raise TypeError("original must be a string")
    if not isinstance(old_snippet, str):
        raise TypeError("old_snippet must be a string")
    if not isinstance(new_snippet, str):
        raise TypeError("new_snippet must be a string")

    count = original.count(old_snippet)

    if count == 0:
        raise ValueError(
            "anchor not found: the provided old_snippet does not appear in the "
            "original text. Refusing to apply a patch with no unique anchor."
        )
    if count > 1:
        raise ValueError(
            f"duplicate anchor: {count} matches found for the provided "
            "old_snippet. A unique anchor is required to avoid ambiguous edits."
        )

    return original.replace(old_snippet, new_snippet, 1)