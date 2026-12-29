import shutil
import inspect
import os
from pathlib import Path

current_dir = Path(
    os.path.dirname(os.path.abspath(inspect.getfile(inspect.currentframe())))
)
dir = os.path.dirname(os.path.abspath(inspect.getfile(inspect.currentframe())))

MINIMAL_MODULES = []  # to include its dependencies

my_cache = {}


def _add_missing_mapping(source, target, service):
    shall_exist = f"{source}:{target}"
    for mapping in service["volumes"]:
        if mapping["source"] == source and mapping["target"] == target:
            break
    else:
        service["volumes"].append(
            {
                "source": source,
                "target": target,
                "type": "bind",
            }
        )


def _replace_links(service):
    """Start order instead of container links.

    Podman's docker API rejects links ("link is not supported"), which aborts
    `odoo up`. Services on the project network reach each other by name anyway,
    so only the start order has to be kept. An alias in a link would be lost;
    console uses none.
    """
    depends_on = service.get("depends_on") or {}
    for link in service.pop("links", None) or []:
        depends_on.setdefault(
            link.split(":")[0],
            {"condition": "service_started", "required": True},
        )
    if depends_on:
        service["depends_on"] = depends_on


def after_compose(config, settings, yml, globals):
    # store also in clear text the requirements
    shutil.copy(
        current_dir.parent / "common_snippets" / "set_docker_group.sh",
        current_dir / "set_docker_group.sh",
    )
    src = current_dir.parent / "zodoo" / "src"
    dest = current_dir / "zodoo_src"
    globals["tools"].sync_folder(src, dest, excludes=[".git"])

    if "console" not in yml["services"]:
        return
    console = yml["services"]["console"]
    path = settings.get("ODOO_IMAGES")
    _add_missing_mapping(path, path, console)
    path = settings.get("HOST_RUN_DIR")
    _add_missing_mapping(path, path, console)
    if str(settings.get("DOCKER_ROOTLESS")).lower() in ("1", "true"):
        _replace_links(console)
