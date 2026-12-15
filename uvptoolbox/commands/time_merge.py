from collections import defaultdict
from pathlib import Path
from datetime import datetime, timedelta
import shutil
import logging
from concurrent.futures import ThreadPoolExecutor
from uvptoolbox.utils import setup_logger, ACQUISITION_FOLDER_PATTERN


def rename_folder_and_files_UsedForMerge(acq_dir: Path, logger: logging.Logger, overwrite: bool) :
    """Rename acquisition folders and data files with _UsedForMerge suffix if needed."""

    status = None
    renamed_files = 0

    if ACQUISITION_FOLDER_PATTERN.match(acq_dir.name): # acq_dir raw acquisition directory, not renamed
        new_dir = acq_dir.with_name(acq_dir.name + "_UsedForMerge")

        if new_dir.exists() : # both acq_dir and acq_dir__UsedForMerge exist
            if overwrite:
                shutil.rmtree(new_dir)
                acq_dir.rename(new_dir)
                acq_dir = new_dir
                logger.debug("UsedForMerge directory already existed, rested from archive: %s", new_dir.name)
                status = "reset"
            else :
                acq_dir = new_dir
                logger.debug("UsedForMerge directory already exists, keeping it: %s", new_dir.name)
                status = "skipped"
        else:
            acq_dir.rename(new_dir)
            acq_dir = new_dir
            logger.debug("Renamed acquisition directory %s", new_dir.name)
            status = "renamed"

    for file in acq_dir.rglob("*_data.txt"):
        if ACQUISITION_FOLDER_PATTERN.match(file.stem.removesuffix("_data")):  # make sure we don't rename a file already named _UsedForMerge_data.txt
            new_file = file.with_name(file.stem.replace("_data", "_UsedForMerge_data") + file.suffix)
            if overwrite or not new_file.exists() :
                file.rename(new_file)
                logger.debug("Renamed data file %s", new_file.name)
                renamed_files += 1

    return status,renamed_files

def concatenate_data_files(data_files: list[Path], logger: logging.Logger):
    """Concatenate multiple UVP data files.

    Returns:
    - header_lines: default header [HW, "", ACQ, ""] taken from the first file that has both lines,
    - data_records: tuples (data line, source acquisition identifier),
    - headers_by_source: header [HW, "", ACQ, ""] of each source acquisition, so that each merged file
      can use the acquisition parameters of its own acquisitions (they may change over time).
    """
    if not data_files:
        return [], [], {}

    data_files = sorted(data_files)

    header_lines = None
    headers_by_source = {}
    data_records = []

    for file_path in data_files:
        source_acquisition_id = file_path.stem.removesuffix("_UsedForMerge_data")
        hw_line = acq_line = None
        with open(file_path, "r") as f:
            for line in f.read().splitlines():
                if line.startswith("HW"):
                    hw_line = line
                elif line.startswith("ACQ"):
                    acq_line = line
                elif line:
                    data_records.append((line, source_acquisition_id))

        if hw_line is None or acq_line is None:
            logger.warning("HW or ACQ line not found in %s, the default header will be used for its data", file_path)
            continue

        headers_by_source[source_acquisition_id] = [hw_line, "", acq_line, ""]
        if header_lines is None:
            header_lines = headers_by_source[source_acquisition_id]

    if header_lines is None:
        logger.error("Unable to find HW and ACQ lines in input files")
        return [], [], {}

    return header_lines, data_records, headers_by_source


def acq_signature(acq_line: str) -> str:
    """ACQ line without its last field (which changes at every acquisition), used to compare acquisition configurations."""
    return ",".join(acq_line.strip().rstrip(";").split(",")[:-1])


def add_headers_to_bins(split_dict: dict, headers_by_source: dict, default_header: list[str], logger: logging.Logger):
    """Prepend to each merged bin the HW/ACQ header of its first (earliest) source acquisition.
    Warn when a bin mixes acquisitions with different acquisition parameters."""
    for key, bin_data in split_dict.items():
        sources = list(bin_data["sources"])  # insertion order = chronological order
        headers = [headers_by_source.get(source, default_header) for source in sources]
        header = headers[0]

        signatures = {acq_signature(h[2]) for h in headers}
        if len(signatures) > 1:
            logger.warning(
                "Merged period %s mixes %d different ACQ configurations, using the ACQ line of its first acquisition (%s): %s",
                key, len(signatures), sources[0], " | ".join(sorted(signatures)))

        bin_data["lines"] = header + bin_data["lines"]

    return split_dict

def get_min_datetime_from_data_records(data_records: list[tuple[str, str]]):
    """Return the earliest datetime found in UVP data records as YYYYMMDD-HHMMSS."""
    datetimes = []

    for line, _source in data_records:
        date_time_str = line.split(",", 1)[0]
        try:
            dt = datetime.strptime(date_time_str, "%Y%m%d-%H%M%S")
        except ValueError:
            try:
                dt = datetime.strptime(date_time_str, "%Y%m%d-%H%M%S-%f")
            except ValueError as e:
                raise ValueError(f"Unsupported datetime format: {date_time_str}") from e
        datetimes.append(dt)

    if not datetimes:
        return None

    return min(datetimes).strftime("%Y%m%d-%H%M%S")



def split_data(data_records: list[tuple[str, str]], time_step: float, start_datetime: str):
    """Split concatenated data (output from concatenate_data_files function) using a start datetime and a time step in hours.
    Headers are added afterwards with add_headers_to_bins."""

    # Initialize a dictionary to store data for each time step
    # "sources" is a dict used as an ordered set (keeps chronological order of acquisitions)
    split_dict = defaultdict(lambda: {"lines": [], "sources": {}})
    start_datetime = datetime.strptime(start_datetime, '%Y%m%d-%H%M%S')
    time_step = float(time_step)

    for line, source in data_records:
        # Extract the date and time from the line
        date_time_str = line.split(',', 1)[0]
        try:
            date_time = datetime.strptime(date_time_str, '%Y%m%d-%H%M%S')
        except ValueError:
            try:
                date_time = datetime.strptime(date_time_str, "%Y%m%d-%H%M%S-%f")
            except ValueError as e:
                raise ValueError(f"Unsupported datetime format: {date_time_str}") from e

        # Check if aquisition is after start_datetime
        if date_time < start_datetime:
            continue

        # Calculate the difference in hours from the start_datetime
        time_difference = (date_time - start_datetime).total_seconds() / 3600
        # Determine the time step index
        time_step_index = int(time_difference / time_step)
        # Append the data to the corresponding time step in the dictionary
        split_dict[time_step_index]["lines"].append(line)
        split_dict[time_step_index]["sources"].setdefault(source)

    return dict(split_dict)


def write_splitted_data(splitted_data: dict, output_folder: Path, time_step: float, start_datetime: str, logger: logging.Logger, overwrite: bool):
    """Write merged/split data files into output folders."""
    
    # Write each time step's data to a separate text file
    step_float = float(time_step)
    start_datetime = datetime.strptime(start_datetime, '%Y%m%d-%H%M%S')

    merged_files = []

    for time_step_index, bin_data in splitted_data.items():
        lines = bin_data["lines"]
        n_sources = len(bin_data["sources"])
        
        # Get the datetime of the first data in the time step
        time_step_datetime = start_datetime + timedelta(hours=time_step_index * step_float)
        datetime_str = time_step_datetime.strftime("%Y%m%d-%H%M%S")

        suffix = f"_Merged-{n_sources:03d}"

        merged_folder = output_folder / f"{datetime_str}{suffix}"
        merged_folder.mkdir(parents=True, exist_ok=True)

        output_file = merged_folder / f"{datetime_str}{suffix}_data.txt"

        if output_file.exists() and not overwrite:
            logger.info("Merged file already exists, skipped: %s", output_file.name)
        else:
            with open(output_file, "w") as f:
                for value in lines:
                    f.write(f"{value}\n")
            logger.info("Merged file written: %s", output_file.name)

        merged_files.append(output_file)

    return merged_files
                    
        
def split_data_by_day(data_records: list[tuple[str, str]], start_datetime: str):
    """Split UVP data lines by day. Headers are added afterwards with add_headers_to_bins."""
    # "sources" is a dict used as an ordered set (keeps chronological order of acquisitions)
    split_dict = defaultdict(lambda: {"lines": [], "sources": {}})
    start_datetime = datetime.strptime(start_datetime, '%Y%m%d-%H%M%S')

    for line, source in data_records:
        # Extract the date and time from the line
        date_time_str = line.split(',', 1)[0]
        try:
            date_time = datetime.strptime(date_time_str, '%Y%m%d-%H%M%S')
        except ValueError:
            date_time = datetime.strptime(date_time_str, '%Y%m%d-%H%M%S-%f')

        # Check if aquisition is after start_datetime
        if date_time < start_datetime:
            continue

        date_str = date_time_str[:8]  # YYYYMMDD
        split_dict[date_str]["lines"].append(line)
        split_dict[date_str]["sources"].setdefault(source)

    return dict(split_dict)

def write_split_by_day_data(split_data : dict, data_dir : Path , logger: logging.Logger, overwrite : bool):
    """Create one merged data folder per day. Write the appropriate data file and copy associated vignettes in a subfolder named "1"."""

    merged_files = []

    for date_str, bin_data in split_data.items():
        lines = bin_data["lines"]
        n_sources = len(bin_data["sources"])

        datetime_str = date_str + "-000000"
        suffix = f"_Merged-{n_sources:03d}"

        # Create daily folder
        merged_folder = data_dir / f"{datetime_str}{suffix}"
        merged_folder.mkdir(parents=True, exist_ok=True)

        # Write daily file
        output_file = merged_folder / f"{datetime_str}{suffix}_data.txt"
        if overwrite or not output_file.exists():
            with open(output_file, 'w') as file:
                for value in lines:
                    file.write(f'{value}\n')
            logger.info("Merged file created: %s", output_file.name)
        elif output_file.exists():
            logger.info("Merged file already existed, skipped: %s", output_file.name)

        merged_files.append(output_file)

    return merged_files

def build_vig_index(vig_paths: list[Path]):
    """
    Index vignettes by acquisition datetime (YYYYMMDD-HHMMSS).
    Example: 20250207-090016-2.vig -> key = 20250207-090016
    """
    index = defaultdict(list)
    for path in vig_paths:
        filename = path.name
        key = filename[:15]
        index[key].append(path)
    return index



def copy_vignettes_for_merged_file(merged_data_file: Path, vig_index: dict, logger: logging.Logger, overwrite: bool):
    """Copy vignettes corresponding to identifiers contained in one merged data file."""
    merged_data_file = Path(merged_data_file)
    output_vig_dir = merged_data_file.parent / "1"
    output_vig_dir.mkdir(parents=True, exist_ok=True)
    
    # list all datetimes
    datetime_list = []
    with open(merged_data_file, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith(("HW", "ACQ")):
                continue
            datetime_list.append(line.split(",")[0][:15])
    datetime_list = list(set(datetime_list)) # remove duplicate if multiple acquisition at the same timestep

    vignettes = []
    for datetime_key in datetime_list :
        if datetime_key in vig_index:
            vignettes.extend(vig_index[datetime_key])

    if not vignettes:
        logger.warning("No vignette to copy for %s", merged_data_file.name)
        return

    copied = skipped = replaced = 0

    for vig in vignettes:
        dst_file = output_vig_dir / vig.name
        if dst_file.exists():
            if overwrite:
                shutil.copyfile(vig, dst_file)
                replaced += 1
            else:
                skipped += 1
        else:
            shutil.copyfile(vig, dst_file)
            copied += 1

    logger.info("Vignettes for %s: %d copied, %d skipped, %d replaced",
                merged_data_file.parent.name,
                copied,
                skipped,
                replaced)


def run(ctx,
        data_dirs: list[Path],
        by_day: bool = True,
        start_datetime: str = None,
        time_step: float = None):
    """Merge acquisitions by time step or by day, and copy corresponding vignettes."""

    logger = setup_logger("uvptoolbox.time_merge", debug=ctx.obj.get("debug", False))

    overwrite = ctx.obj.get("overwrite", False)
    threads = ctx.obj.get("threads", 1)

    logger.info("Starting time-merge")
    logger.info("Processing %d acquisition setup folder(s)", len(data_dirs))
    logger.info("Overwrite existing outputs: %s", overwrite)
    if time_step :
        logger.info("Merging acquisitions by time step: %s hours", time_step)
    else:
        logger.info("Merging acquisitions by day.")
    if start_datetime:
        logger.info("Acquisitions before %s will not be considered.", start_datetime)
    if threads > 1:
        logger.info("Parallel threads for vignette copy: %d", threads)
    
    for data_dir in data_dirs:
        logger.info("Processing folder: %s", data_dir)

        counters = {"reset": 0, "renamed": 0, "skipped": 0, "renamed_files": 0}
        for acq_dir in data_dir.iterdir():
            status,renamed_files = rename_folder_and_files_UsedForMerge(acq_dir,logger=logger,overwrite=overwrite)
            if status is not None:
                counters[status] += 1
            counters["renamed_files"] += renamed_files

        logger.info("Renaming before processing : \n "
                    "- %d directories renamed with _UsedForMerge extension \n "
                    "- %d directories skipped because already named with _UsedForMerge extension \n "
                    "- %d directories renamed with _UsedForMerge extension overwriting an already present directory \n "
                    "- %d data files renamed with _UsedForMerge_data.txt extension",
                    counters["renamed"],
                    counters["skipped"],
                    counters["reset"],
                    counters["renamed_files"],)

        data_files = sorted(data_dir.rglob("*_UsedForMerge_data.txt"))
        if not data_files:
            logger.warning("No data files found in %s, skipping.", data_dir)
            continue
        logger.info("Number of acquisition data files named *_UsedForMerge_data.txt found: %s", len(data_files))
        
        header_lines, data_records, headers_by_source = concatenate_data_files(data_files, logger=logger)
        if not header_lines or not data_records:
            logger.warning("No mergeable data found in %s, skipping.", data_dir)
            continue

        current_start_datetime = start_datetime # don't modify start_datetime of other directories to be treated
        if current_start_datetime is None:
            current_start_datetime = get_min_datetime_from_data_records(data_records)
        logger.info("Stating at date : %s", current_start_datetime)


        if by_day:
            split_dict = split_data_by_day(data_records, current_start_datetime)
            add_headers_to_bins(split_dict, headers_by_source, header_lines, logger=logger)
            merged_files = write_split_by_day_data(split_dict, data_dir, logger=logger,overwrite=overwrite)

        else:
            split_dict = split_data(data_records, time_step, current_start_datetime)
            add_headers_to_bins(split_dict, headers_by_source, header_lines, logger=logger)
            merged_files = write_splitted_data(split_dict, data_dir, time_step, current_start_datetime, logger=logger,overwrite=overwrite)
        
        vig_list = [vig for vig in data_dir.rglob("*.vig") if "_Merged" not in str(vig)]
        vig_index = build_vig_index(vig_list)

        with ThreadPoolExecutor(max_workers=threads) as executor:
            list(executor.map(lambda merged_file: copy_vignettes_for_merged_file(merged_file, vig_index, logger=logger, overwrite=overwrite), merged_files))

    logger.info("Finished time-merge")

