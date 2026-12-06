import hashlib
import secrets
import shlex
from io import StringIO
from pathlib import Path

from dotenv import dotenv_values
from pyinfra import host
from pyinfra import logger
from pyinfra.api.facts import FactBase
from pyinfra.facts.files import FindFiles
from pyinfra.facts.hardware import Cpus
from pyinfra.operations import files
from pyinfra.operations import server
from pyinfra.operations import systemd

from infra.cli.registry import Command
from infra.cli.registry import step
from infra.cli.subcommand_helpers import make_service_subcommand
from infra.services.nginx import DEFAULT_SERVICE_USER as DEFAULT_NGINX_SERVICE_USER
from infra.services.nginx import DEFAULT_SERVICE_HOME as DEFAULT_NGINX_SERVICE_HOME

DEFAULT_SERVICE_USER = "erpnext"
DEFAULT_SERVICE_HOME = Path("/srv") / DEFAULT_SERVICE_USER

RESOURCES = Path(__file__).parent.resolve() / "resources"
TEMPLATE_DOTENV_PATH = RESOURCES / "template.env.jinja"

ERPNextSubCommand = make_service_subcommand(DEFAULT_SERVICE_USER, DEFAULT_SERVICE_HOME)


# noinspection method-may-be-static,method-overriding
class PodmanSecretExists(FactBase):
    def requires_command(self, secret_name: str) -> str:
        return "podman"

    def command(self, secret_name: str) -> str:
        return f'podman secret exists {shlex.quote(secret_name)} && echo true || echo false'

    def process(self, output: str) -> bool:
        return output[0].strip() == "true"


class Setup(ERPNextSubCommand):
    """
    Performs initial setup required to deploy ERPNext on a fresh server.
    """

    param_help = {
        "sites": "Comma-separated list of sites to initialize using `bench new-site`. ",
        "gunicorn_workers": "Set to 0 to automatically calculate with the formula (2 x number of CPU cores) + 1.",
        "db_password": "Leave empty to generate a random password. "
                       "An existing password file will only be overridden if a non-empty value is explicitly provided.",
        "podman_network_subnet": "Subnet to use for erpnext.network. "
                                 "The same value is passed to UPSTREAM_REAL_IP_ADDRESS to configure the public nginx "
                                 "instance as a trusted source."
    }

    def __init__(
            self,
            sites: str,
            db_password: str,
            gunicorn_workers: int = 0,
            podman_network_subnet: str = "10.80.0.0/24",  # The default podman allocation pool starts from 10.88.0.0/16
            nginx_service_user: str = DEFAULT_NGINX_SERVICE_USER,
            nginx_service_home: Path = DEFAULT_NGINX_SERVICE_HOME,
            *args,
            **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.sites = {site.strip() for site in sites.split(",") if site.strip()}
        self.db_password = db_password
        self.gunicorn_workers = gunicorn_workers if gunicorn_workers != 0 else host.get_fact(Cpus) * 2 + 1
        self.podman_network_subnet = podman_network_subnet
        self.nginx_service_user = nginx_service_user
        self.nginx_service_home = nginx_service_home

    @property
    def dotenv(self) -> dict:
        rendered_dotenv = self.render_template_file(
            path=TEMPLATE_DOTENV_PATH,
            gunicorn_workers=self.gunicorn_workers,
            sites=self.sites,
            podman_network_subnet=self.podman_network_subnet,
        )
        return dotenv_values(stream=StringIO(rendered_dotenv))

    @step
    def generate_env(self):
        # noinspection bad-argument-type
        files.template(
            src=str(TEMPLATE_DOTENV_PATH),
            dest=str(self.service_home / ".env"),
            mode=600,
            user=self.service_user,
            group=self.service_user,
            _sudo=True,
            _sudo_user=self.service_user,

            gunicorn_workers=self.gunicorn_workers,
            sites=self.sites,
            podman_network_subnet=self.podman_network_subnet,
        )

    @step
    def generate_db_password_secret(self, secret_name: str = "DB_PASSWORD"):
        secret_already_exists = host.get_fact(
            PodmanSecretExists,
            secret_name,
            _sudo=True,
            _sudo_user=self.service_user,
            _chdir=str(self.service_home),
        )
        if secret_already_exists:
            if self.db_password:
                overwrite = input(
                    "An explicit non-empty DB_PASSWORD was provided, but a value already exists. "
                    "Overwrite the existing secret? [y/N]: "
                ).lower() == "y"

                if not overwrite:
                    return
            else:
                logger.info(
                    "DB_PASSWORD secret already exists and no password was provided, "
                    "will skip creation..."
                )
                return
        else:
            if not self.db_password:
                logger.info(
                    "DB_PASSWORD secret does not exist and no password was provided, "
                    "will auto-generate a secure password value..."
                )
                self.db_password = secrets.token_urlsafe(32)

        # The reason to create the password using a file as the source instead of an env var is to prevent leaking the
        # password through process inspection.
        db_password_buffer = str(self.service_home / ".db_password_buffer")

        files.put(
            src=StringIO(self.db_password),
            dest=db_password_buffer,
            mode=400,
            user=self.service_user,
            group=self.service_user,
            _sudo=True,
        )

        server.shell(
            commands=[
                f"podman secret create --replace {shlex.quote(secret_name)} {shlex.quote(db_password_buffer)}"],
            _sudo=True,
            _sudo_user=self.service_user,
            _chdir=str(self.service_home),
        )

        files.file(
            path=db_password_buffer,
            present=False,
            _sudo=True,
        )

    @step
    def sync_frappe_docker_repo(self):
        # TODO: rsync directly as service_user to final destination
        #       when https://github.com/pyinfra-dev/pyinfra/pull/1950 is released.
        files.rsync(
            src=str(RESOURCES / "frappe_docker"),
            dest="/tmp",
            flags=["-rlpt", "--delete", "--exclude=.git"],
            # _sudo=True,
            # _sudo_user=service_user,
        )

        # `files.copy` cannot be used here because it will raise an exception if the source directory does not exist during
        # plan-time. On a fresh install, the directory does not exist yet because the preceding rsync operation executes
        # after this check.
        server.shell(
            commands=f"cp -a /tmp/frappe_docker {shlex.quote(str(self.service_home))}",
            _sudo=True,
            _sudo_user=self.service_user,
        )

    @step
    def sync_apps_json(self):
        files.put(
            src=str(RESOURCES / "apps.json"),
            dest=str(self.service_home / "apps.json"),
            user=self.service_user,
            group=self.service_user,
            mode=600,
            _sudo=True,
            _sudo_user=self.service_user,
        )

    @step
    def build_image(self):
        systemd.service(
            service="erpnext-custom-build.service",
            user_mode=True,
            user_name=self.service_user,
            _sudo=True,
        )

    @step
    def init_sites(self):
        for site in self.sites:
            systemd.service(
                service=f"erpnext-init-site@{site}.service",
                running=True,
                user_mode=True,
                user_name=self.service_user,
                _sudo=True,
            )

    @step
    def sync_nginx_confs(self, delete=True):
        for site in self.sites:
            # noinspection bad-argument-type
            files.template(
                src=str(RESOURCES / "nginx.conf.jinja"),
                dest=str(self.nginx_service_home / "conf.d" / f"erpnext-{site}.conf"),
                mode=600,
                user=self.nginx_service_user,
                group=self.nginx_service_user,
                _sudo=True,
                _sudo_user=self.nginx_service_user,

                server_name=site,
                **self.dotenv,
            )

        # Delete configs for sites not present in the current value of the --sites option.
        if not delete:
            return

        all_erpnext_confs = host.get_fact(
            FindFiles,
            str(self.nginx_service_home / "conf.d"),
            fname="erpnext-*.conf",
        )
        desired_conf_names = [f"erpnext-{site}.conf" for site in self.sites]
        for conf in all_erpnext_confs:
            if Path(conf).name in desired_conf_names:
                continue
            files.file(
                path=conf,
                present=False,
            )

    def run(self):
        self.create_service_user()
        self.generate_env()
        self.generate_db_password_secret()

        template_kwargs = self.dotenv
        template_kwargs["APPS_JSON_HASH"] = hashlib.sha256((RESOURCES / "apps.json").read_bytes()).hexdigest()
        self.sync_template_directory(
            RESOURCES / "quadlets",
            self.service_home / ".config/containers/systemd",
            **template_kwargs,
        )
        self.sync_template_directory(
            RESOURCES / "systemd",
            self.service_home / ".config/systemd/user",
            **template_kwargs,
        )

        self.systemd_daemon_reload()
        self.sync_frappe_docker_repo()
        self.sync_apps_json()
        self.build_image()
        self.restart_service("erpnext.target")
        self.init_sites()
        self.sync_nginx_confs()


class Deploy(ERPNextSubCommand):
    """
    Deploys ERPNext according to the current configuration.
    Requires that the setup command has run successfully at least once.
    """


class ERPNext(Command):
    """
    Deploys ERPNext. Requires `nginx setup` to have run successfully.
    """
    subcommands = [
        Setup,
        Deploy,
    ]
