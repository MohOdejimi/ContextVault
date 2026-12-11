import re
from dataclasses import dataclass
from typing import Optional, List

from transformers import PreTrainedTokenizerFast

from .document_extraction import PDFBlockMetaData, SourceLocation
from .document_normalization import NormalizedResult


@dataclass(frozen=True)
class ChunkSource:
    source_location: SourceLocation
    origin_field: str
    start_char: int
    end_char: int
    page_number: Optional[int] = None
    pdf_metadata: Optional[PDFBlockMetaData] = None


@dataclass(frozen=True)
class PreparedContentUnit:
    text: str
    kind: str
    source: ChunkSource
    separator_before: str = "\n\n"
    keep_with_next: bool = False
    preferred_split_offsets: tuple[int, ...] = ()


@dataclass
class DocumentChunk:
    document_id: int
    chunk_index: int
    text: str
    token_count: int
    sources: list[ChunkSource]
    embedding: Optional[List[float]] = None


@dataclass(frozen=True)
class ProvenanceMapping:
    # Character positions in the current assembled chunk (end is exclusive).
    chunk_start: int
    chunk_end: int
    # Character positions in the original normalized source segment.
    source: ChunkSource


HARD_MAXIMUM = 480
TARGET_CHUNK_SIZE = 350
OVERLAP_TOKENS = 30


def _get_separator(kind: str) -> str:
    """Return the separator to insert before a prepared unit of this kind."""
    if kind in {"list_item", "table_row", "line"}:
        return "\n"
    if kind == "inline":
        return ""
    return "\n\n"


def _get_newline_split_offsets(text: str) -> tuple[int, ...]:
    """Return offsets immediately after newline characters, excluding EOF."""
    return tuple(
        index + 1
        for index, character in enumerate(text[:-1])
        if character == "\n"
    )


def _get_pdf_split_offsets(
    text: str,
    metadata: PDFBlockMetaData,
) -> tuple[int, ...]:
    """Return PDF line boundaries only when they match the normalized block."""
    lines = metadata.lines
    if len(lines) < 2:
        return ()

    reconstructed_text = "\n".join(line.text for line in lines)
    if reconstructed_text != text:
        return ()

    offsets: list[int] = []
    cursor = 0
    for line in lines[:-1]:
        cursor += len(line.text)
        offsets.append(cursor + 1)  # Include the newline in the preceding part.
        cursor += 1

    return tuple(offsets)


def _prepare_unit(
    result: NormalizedResult,
    *,
    preferred_split_offsets: tuple[int, ...] = (),
) -> PreparedContentUnit:
    segment = result.extracted_segment
    if segment is None:
        raise ValueError("Cannot prepare a result without an extracted segment.")

    text = segment.text
    source = ChunkSource(
        source_location=segment.source_location,
        origin_field=segment.origin_field,
        start_char=0,
        end_char=len(text),
        page_number=segment.page_number,
        pdf_metadata=result.pdf_metadata,
    )

    return PreparedContentUnit(
        text=text,
        kind=segment.source_location.kind,
        source=source,
        separator_before=_get_separator(segment.source_location.kind),
        keep_with_next=(segment.source_location.kind == "heading"),
        preferred_split_offsets=preferred_split_offsets,
    )


def prepare_content_units(
    normalized_results: list[NormalizedResult],
) -> list[PreparedContentUnit]:
    """Convert normalized extraction results into structure-aware units."""
    prepared_units: list[PreparedContentUnit] = []

    for result in normalized_results:
        segment = result.extracted_segment
        if segment is None:
            # Diagnostic-only extraction results do not become content units.
            continue

        text = segment.text
        if not text or not text.strip():
            continue

        kind = segment.source_location.kind
        split_offsets: tuple[int, ...] = ()

        if kind == "block" and result.pdf_metadata is not None:
            split_offsets = _get_pdf_split_offsets(text, result.pdf_metadata)
        elif kind == "code_block":
            split_offsets = _get_newline_split_offsets(text)

        prepared_units.append(
            _prepare_unit(result, preferred_split_offsets=split_offsets)
        )

    return prepared_units


def _require_fast_tokenizer(tokenizer: PreTrainedTokenizerFast) -> None:
    """Offset mappings used for overlap require a Hugging Face fast tokenizer."""
    if not getattr(tokenizer, "is_fast", False):
        raise TypeError(
            "Chunking requires a fast tokenizer because overlap provenance "
            "uses character offset mappings. Load the tokenizer with use_fast=True."
        )


def _token_count(text: str, tokenizer: PreTrainedTokenizerFast) -> int:
    return len(tokenizer(text, add_special_tokens=False)["input_ids"])


def _regex_split_offsets(text: str, pattern: str) -> tuple[int, ...]:
    """Return character offsets immediately after each regex match."""
    return tuple(match.end() for match in re.finditer(pattern, text))


def _find_recursive_split_offset(
    unit: PreparedContentUnit,
    tokenizer: PreTrainedTokenizerFast,
) -> int:
    """Choose a balanced split, preferring structural boundaries near the middle."""
    text = unit.text
    midpoint = len(text) // 2
    lower_bound = max(1, len(text) // 4)
    upper_bound = min(len(text) - 1, (len(text) * 3) // 4)

    candidate_groups = (
        unit.preferred_split_offsets,
        _regex_split_offsets(text, r"\n{2,}"),
        _regex_split_offsets(text, r"\n"),
        _regex_split_offsets(text, r"(?<=[.!?])\s+"),
        _regex_split_offsets(text, r"\s+"),
    )

    for candidates in candidate_groups:
        usable = [
            offset
            for offset in candidates
            if lower_bound <= offset <= upper_bound
        ]
        if usable:
            return min(usable, key=lambda offset: abs(offset - midpoint))

    # Last structured fallback: a tokenizer boundary near the character midpoint.
    encoding = tokenizer(
        text,
        return_offsets_mapping=True,
        add_special_tokens=False,
    )
    token_boundaries = [
        end
        for start, end in encoding["offset_mapping"]
        if start < end and lower_bound <= end <= upper_bound
    ]
    if token_boundaries:
        return min(token_boundaries, key=lambda offset: abs(offset - midpoint))

    # Guaranteed progress for long unbroken text.
    return midpoint


def _make_unit_fragment(
    unit: PreparedContentUnit,
    start: int,
    end: int,
) -> PreparedContentUnit:
    """Create a text slice with source offsets and structural hints rebased."""
    if not 0 <= start < end <= len(unit.text):
        raise ValueError("Invalid prepared-unit fragment boundaries.")

    source = unit.source
    if source.end_char - source.start_char != len(unit.text):
        raise ValueError(
            "PreparedContentUnit source range must match the unit text length."
        )

    fragment_offsets = tuple(
        offset - start
        for offset in unit.preferred_split_offsets
        if start < offset < end
    )

    return PreparedContentUnit(
        text=unit.text[start:end],
        kind=unit.kind,
        source=ChunkSource(
            source_location=source.source_location,
            origin_field=source.origin_field,
            start_char=source.start_char + start,
            end_char=source.start_char + end,
            page_number=source.page_number,
            pdf_metadata=source.pdf_metadata,
        ),
        # The original text slice already contains its delimiters. Do not insert
        # another separator between fragments of the same original unit.
        separator_before=unit.separator_before if start == 0 else "",
        # Only the final fragment remains attached to the following unit.
        keep_with_next=unit.keep_with_next if end == len(unit.text) else False,
        preferred_split_offsets=fragment_offsets,
    )


def recursive_text_splitter(
    oversized_unit: PreparedContentUnit,
    tokenizer: PreTrainedTokenizerFast,
    chunk_size: int,
) -> list[PreparedContentUnit]:
    """Recursively split one oversized unit while preserving text and provenance."""
    _require_fast_tokenizer(tokenizer)
    if chunk_size < 1:
        raise ValueError("chunk_size must be greater than zero.")

    if not oversized_unit.text:
        return [oversized_unit]

    if (
        oversized_unit.source.end_char - oversized_unit.source.start_char
        != len(oversized_unit.text)
    ):
        raise ValueError(
            "PreparedContentUnit source range must match the unit text length."
        )

    if _token_count(oversized_unit.text, tokenizer) <= chunk_size:
        return [oversized_unit]

    if len(oversized_unit.text) == 1:
        raise ValueError(
            "A single character exceeds the requested tokenizer limit; "
            "the unit cannot be split further."
        )

    split_offset = _find_recursive_split_offset(oversized_unit, tokenizer)
    if not 0 < split_offset < len(oversized_unit.text):
        raise ValueError("Recursive splitter could not find a valid split point.")

    left = _make_unit_fragment(oversized_unit, 0, split_offset)
    right = _make_unit_fragment(
        oversized_unit,
        split_offset,
        len(oversized_unit.text),
    )

    return recursive_text_splitter(left, tokenizer, chunk_size) + recursive_text_splitter(
        right,
        tokenizer,
        chunk_size,
    )


def _expand_oversized_units(
    prepared_units: list[PreparedContentUnit],
    tokenizer: PreTrainedTokenizerFast,
) -> list[PreparedContentUnit]:
    """Split only individual units that exceed the hard maximum."""
    expanded_units: list[PreparedContentUnit] = []

    for unit in prepared_units:
        if _token_count(unit.text, tokenizer) > HARD_MAXIMUM:
            fragments = recursive_text_splitter(
                unit,
                tokenizer,
                TARGET_CHUNK_SIZE,
            )
            if any(_token_count(fragment.text, tokenizer) > HARD_MAXIMUM for fragment in fragments):
                raise RuntimeError("Recursive splitting returned a fragment over the hard maximum.")
            expanded_units.extend(fragments)
        else:
            expanded_units.append(unit)

    return expanded_units


def _slice_provenance_mappings(
    mappings: list[ProvenanceMapping],
    slice_start: int,
    slice_end: int,
) -> list[ProvenanceMapping]:
    """Clip mappings to a text slice and rebase them to the slice's coordinates."""
    sliced_mappings: list[ProvenanceMapping] = []

    for mapping in mappings:
        intersection_start = max(mapping.chunk_start, slice_start)
        intersection_end = min(mapping.chunk_end, slice_end)
        if intersection_start >= intersection_end:
            continue

        source_start = mapping.source.start_char + (
            intersection_start - mapping.chunk_start
        )
        source_end = mapping.source.start_char + (
            intersection_end - mapping.chunk_start
        )
        source_fragment = ChunkSource(
            source_location=mapping.source.source_location,
            origin_field=mapping.source.origin_field,
            start_char=source_start,
            end_char=source_end,
            page_number=mapping.source.page_number,
            pdf_metadata=mapping.source.pdf_metadata,
        )
        sliced_mappings.append(
            ProvenanceMapping(
                chunk_start=intersection_start - slice_start,
                chunk_end=intersection_end - slice_start,
                source=source_fragment,
            )
        )

    return sliced_mappings


def _extract_overlap(
    text: str,
    mappings: list[ProvenanceMapping],
    tokenizer: PreTrainedTokenizerFast,
    overlap_tokens: int,
) -> tuple[str, list[ProvenanceMapping]]:
    """Return the final N tokens of text and their correctly rebased provenance."""
    if not text or overlap_tokens <= 0:
        return "", []

    encoding = tokenizer(
        text,
        return_offsets_mapping=True,
        add_special_tokens=False,
    )
    valid_offsets = [
        (start, end)
        for start, end in encoding["offset_mapping"]
        if start < end
    ]
    if not valid_offsets:
        return "", []

    selected_offsets = valid_offsets[-overlap_tokens:]
    overlap_start = selected_offsets[0][0]
    overlap_end = selected_offsets[-1][1]
    if overlap_start >= overlap_end:
        return "", []

    overlap_text = text[overlap_start:overlap_end]
    overlap_mappings = _slice_provenance_mappings(
        mappings,
        overlap_start,
        overlap_end,
    )
    return overlap_text, overlap_mappings


def token_assembler(
    prepared_units: list[PreparedContentUnit],
    document_id: int,
    tokenizer: PreTrainedTokenizerFast,
) -> list[DocumentChunk]:
    """Assemble prepared units into chunks without exceeding the hard maximum.

    Individually oversized units are split before assembly. If combining two
    otherwise valid units would exceed HARD_MAXIMUM, the current chunk is
    finalized and the incoming unit is retried separately.
    """
    _require_fast_tokenizer(tokenizer)
    if TARGET_CHUNK_SIZE > HARD_MAXIMUM:
        raise ValueError("TARGET_CHUNK_SIZE cannot exceed HARD_MAXIMUM.")

    units = _expand_oversized_units(prepared_units, tokenizer)

    document_chunks: list[DocumentChunk] = []
    current_chunk_text = ""
    provenance_mapping: list[ProvenanceMapping] = []
    current_token_count = 0
    chunk_index = 0
    has_new_content = False
    pending_heading = False

    def clear_builder() -> None:
        nonlocal current_chunk_text
        nonlocal provenance_mapping
        nonlocal current_token_count
        nonlocal has_new_content
        nonlocal pending_heading

        current_chunk_text = ""
        provenance_mapping = []
        current_token_count = 0
        has_new_content = False
        pending_heading = False

    def emit_current(carry_overlap: bool) -> None:
        nonlocal current_chunk_text
        nonlocal provenance_mapping
        nonlocal current_token_count
        nonlocal chunk_index
        nonlocal has_new_content
        nonlocal pending_heading

        old_text = current_chunk_text
        old_mappings = list(provenance_mapping)

        if has_new_content and old_text:
            actual_token_count = _token_count(old_text, tokenizer)
            if actual_token_count > HARD_MAXIMUM:
                raise RuntimeError(
                    f"Refusing to emit chunk {chunk_index}: "
                    f"{actual_token_count} tokens exceeds {HARD_MAXIMUM}."
                )

            document_chunks.append(
                DocumentChunk(
                    document_id=document_id,
                    chunk_index=chunk_index,
                    text=old_text,
                    token_count=actual_token_count,
                    sources=[mapping.source for mapping in old_mappings],
                )
            )
            chunk_index += 1

        if carry_overlap and has_new_content:
            current_chunk_text, provenance_mapping = _extract_overlap(
                old_text,
                old_mappings,
                tokenizer,
                OVERLAP_TOKENS,
            )
            current_token_count = _token_count(current_chunk_text, tokenizer)
        else:
            current_chunk_text = ""
            provenance_mapping = []
            current_token_count = 0

        # The new builder contains overlap only until another unit is appended.
        has_new_content = False
        pending_heading = False

    def trim_overlap_to_fit(unit: PreparedContentUnit) -> None:
        """Reduce carried overlap until the next unit fits the hard maximum."""
        nonlocal current_chunk_text
        nonlocal provenance_mapping
        nonlocal current_token_count

        old_overlap_text = current_chunk_text
        old_overlap_mappings = list(provenance_mapping)
        maximum_overlap = min(
            OVERLAP_TOKENS,
            _token_count(old_overlap_text, tokenizer),
        )

        for overlap_size in range(maximum_overlap, -1, -1):
            overlap_text, overlap_mappings = _extract_overlap(
                old_overlap_text,
                old_overlap_mappings,
                tokenizer,
                overlap_size,
            )
            separator = unit.separator_before if overlap_text else ""
            candidate = overlap_text + separator + unit.text

            if _token_count(candidate, tokenizer) <= HARD_MAXIMUM:
                current_chunk_text = overlap_text
                provenance_mapping = overlap_mappings
                current_token_count = _token_count(overlap_text, tokenizer)
                return

        # With no overlap, an individually valid unit must fit by itself.
        current_chunk_text = ""
        provenance_mapping = []
        current_token_count = 0

    for unit in units:
        if not unit.text:
            continue

        if unit.source.end_char - unit.source.start_char != len(unit.text):
            raise ValueError(
                "PreparedContentUnit source range must match the unit text length."
            )

        # A heading starts a new section. Do not carry overlap across that boundary.
        if unit.keep_with_next:
            if has_new_content:
                emit_current(carry_overlap=False)
            else:
                clear_builder()

        while True:
            separator = unit.separator_before if current_chunk_text else ""
            candidate_text = current_chunk_text + separator + unit.text
            candidate_token_count = _token_count(candidate_text, tokenizer)

            if candidate_token_count > HARD_MAXIMUM:
                if has_new_content:
                    # If this builder is a heading waiting for its content, keep
                    # the heading separate rather than breaking the hard limit.
                    emit_current(carry_overlap=not pending_heading)
                    continue

                if current_chunk_text:
                    # The builder contains only overlap. Shrink it before retrying.
                    trim_overlap_to_fit(unit)
                    continue

                # Preprocessing should have split any individually oversized unit.
                raise RuntimeError(
                    "An incoming prepared unit exceeds HARD_MAXIMUM after "
                    "oversized-unit preprocessing."
                )

            incoming_start = len(current_chunk_text) + len(separator)
            candidate_mappings = list(provenance_mapping)
            candidate_mappings.append(
                ProvenanceMapping(
                    chunk_start=incoming_start,
                    chunk_end=incoming_start + len(unit.text),
                    source=unit.source,
                )
            )

            was_pending_heading = pending_heading
            current_chunk_text = candidate_text
            provenance_mapping = candidate_mappings
            current_token_count = candidate_token_count
            has_new_content = True

            if unit.keep_with_next:
                pending_heading = True
            elif was_pending_heading:
                pending_heading = False

            # TARGET is a packing preference; HARD_MAXIMUM is the invariant.
            # Keep a heading pending until its following unit has been considered.
            if current_token_count > TARGET_CHUNK_SIZE and not pending_heading:
                emit_current(carry_overlap=True)

            break

    # Do not emit a builder that contains only overlap from the previous chunk.
    if has_new_content:
        emit_current(carry_overlap=False)

    return document_chunks
