"""Central filesystem paths for the MARS application.

All persistent data (assessments, logs, CSVs) lives under a single root so it
survives being packaged into a built executable (PyInstaller/Nuitka), where the
current working directory is not a reliable place to write.

Folder structure mirrors HomerPlutoData so data can be handled uniformly:

    HomerMarsData/
    ├── fullassessment/
    │   └── <patient>/
    │       └── <limb>/          (lowercase: right / left)
    │           ├── <tp>.locked  (e.g. A0.locked)
    │           └── <tp>/        (e.g. A0/)
    │               └── <limb_prefix>_<tp>_<YYYYMMDD>_<HHMMSS>/
    │                   └── *.csv
    ├── screening/
    │   └── <patient>/
    │       └── <limb>/
    │           ├── Screening.locked
    │           └── Screening/
    │               └── <limb_prefix>_Screening_<YYYYMMDD>_<HHMMSS>/
    │                   └── *.csv
    ├── logs/
    └── config.json
"""

import json
from pathlib import Path

APP_DIR_NAME = "HomerMARSData"


def get_data_dir() -> Path:
    """Return the data root, creating it if needed.

    Returns ``~/Documents/HomerMarsData``. On Windows this resolves to the
    user's Documents folder regardless of where the app was launched from.
    """
    data_dir = Path.home() / "Documents" / APP_DIR_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_assessment_dir(patient_id: str, limb: str, time_point: str) -> Path:
    """Return the time-point directory for a patient's assessment data.

    Layout (matches Pluto):
        Screening:   <root>/screening/<patient>/<limb>/Screening/
        A0/A1/A2:    <root>/fullassessment/<patient>/<limb>/<time_point>/

    Session folders live beneath this directory. The directory itself is not
    created here; callers create it when writing.
    """
    root = get_data_dir()
    limb_lower = limb.lower()
    if time_point == "Screening":
        return root / "screening" / patient_id / limb_lower / "Screening"
    return root / "fullassessment" / patient_id / limb_lower / time_point


def get_log_dir(patient_id: str = "") -> Path:
    """Return the log directory, creating it if needed."""
    log_dir = get_data_dir() / "logs"
    if patient_id:
        log_dir = log_dir / patient_id
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def get_config_file() -> Path:
    """Return the path to the application config JSON (in the data root)."""
    return get_data_dir() / "config.json"


def load_config() -> dict:
    """Load the config dict, returning {} if missing or unreadable."""
    cfg = get_config_file()
    if cfg.exists():
        try:
            with open(cfg, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_config(config: dict) -> None:
    """Write the config dict to the config JSON."""
    with open(get_config_file(), "w") as f:
        json.dump(config, f, indent=2)


def get_saved_com_port() -> str | None:
    """Return the saved COM port, or None if not configured."""
    return load_config().get("com_port")


def set_saved_com_port(port: str) -> None:
    """Persist the chosen COM port to the config JSON."""
    config = load_config()
    config["com_port"] = port
    save_config(config)


def get_all_patient_ids() -> list:
    """Return all known patient IDs found under the screening and fullassessment
    trees, sorted alphabetically.
    """
    root = get_data_dir()
    ids = set()
    for tree in ("screening", "fullassessment"):
        tree_dir = root / tree
        if not tree_dir.exists():
            continue
        ids.update(p.name for p in tree_dir.iterdir() if p.is_dir())
    return sorted(ids)


ASSESSMENT_SUMMARY_FILENAMES = {
    "AP": "ap-rom.csv",
    "ML": "ml-rom.csv",
    "MLAP": "mlap-rom.csv",
    "ArmWeight": "armweight.csv",
    "DiscreteReaching": "discrete-reach.csv",
}


def get_completed_assessment_types(patient_id: str, time_point: str) -> set:
    """Return which assessment types have a saved summary CSV for this
    patient_id + time_point, checking both limbs.
    """
    completed = set()
    for assess_type, filename in ASSESSMENT_SUMMARY_FILENAMES.items():
        for limb in ("left", "right"):
            parent_dir = get_assessment_dir(patient_id, limb, time_point)
            if not parent_dir.exists():
                continue
            if any(parent_dir.glob(f"*/{filename}")):
                completed.add(assess_type)
                break
    return completed


def get_lock_file(patient_id: str, time_point: str, limb: str = "right") -> Path:
    """Return the lock-marker path for a patient's limb + time point.

    Matches Pluto layout — the lock sits alongside the time-point folder:
        Screening:   <root>/screening/<patient>/<limb>/Screening.locked
        A0/A1/A2:    <root>/fullassessment/<patient>/<limb>/<time_point>.locked
    """
    root = get_data_dir()
    limb_lower = limb.lower()
    if time_point == "Screening":
        return root / "screening" / patient_id / limb_lower / "Screening.locked"
    return root / "fullassessment" / patient_id / limb_lower / f"{time_point}.locked"
