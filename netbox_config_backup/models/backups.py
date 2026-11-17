import logging
import os
import uuid
from typing import Dict, List, Optional, Any

from django.db import models
from django.urls import reverse
from django.utils import timezone

from dcim.models import Device
from netbox.models import PrimaryModel
from ..choices import FileTypeChoices

from ..choices.status import StatusChoices
from ..git import repository, GitBackup

from ..querysets import BackupQuerySet
from ..utils import Differ

logger = logging.getLogger("netbox_config_backup")


class Backup(PrimaryModel):
    name = models.CharField(max_length=255, unique=True)
    uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=50, choices=StatusChoices, default=StatusChoices.STATUS_ACTIVE)
    device = models.ForeignKey(
        to=Device,
        on_delete=models.SET_NULL,
        related_name='backups',
        blank=True,
        null=True,
    )
    ip = models.ForeignKey(to='ipam.IPAddress', on_delete=models.SET_NULL, blank=True, null=True)
    config_status = models.BooleanField(default=False)

    objects = BackupQuerySet.as_manager()

    class Meta:
        ordering = ('name',)

    def get_absolute_url(self):
        return reverse('plugins:netbox_config_backup:backup', args=[self.pk])

    def __str__(self):
        return self.name

    def get_config(self, index='HEAD') -> Dict[str, str]:

        running = repository.read(f'{self.uuid}.{FileTypeChoices.TYPE_RUNNING}')
        startup = repository.read(f'{self.uuid}.{FileTypeChoices.TYPE_STARTUP}')

        return {
            FileTypeChoices.TYPE_RUNNING: running if running is not None else '',
            FileTypeChoices.TYPE_STARTUP: startup if startup is not None else '',
        }

    def write_config(
        self, configs: Dict[str, str], files: tuple = (FileTypeChoices.TYPE_RUNNING, FileTypeChoices.TYPE_STARTUP)
    ) -> List[Dict[str, str]]:
        """Write configuration files to the repository.

        Args:
            configs: Dictionary of configuration types and their content
            files: Tuple of file types to write

        Returns:
            List of changed files with metadata
        """
        stored_configs = self.get_config()
        changes = []
        for file in files:
            stored = stored_configs.get(file) if stored_configs.get(file) is not None else ''
            current = configs.get(file) if configs.get(file) is not None else ''
            if Differ(stored, current).is_diff():
                path = f'{repository.location}{os.path.sep}{self.uuid}.{file}'
                changes.append({'name': f'{self.name}', 'uuid': f'{self.uuid}', 'path': f'{path}'})
                with open(path, 'w') as f:
                    f.write(current)

        return changes

    @staticmethod
    def commit(jobs: Optional[List[Any]] = None, backups: Optional[List[Any]] = None) -> Any:
        """Commit backup changes to the repository.

        Args:
            jobs: List of BackupJob objects to extract backup names from
            backups: List of backup objects or names

        Returns:
            The commit object from the repository
        """
        status = repository.status()
        if len(status.unstaged) > 0:
            if backups is None:
                backups = []
            uuids = []
            files = [file.decode('ascii') for file in status.unstaged]
            for file in files:
                uuids.append(file.split('.')[0])
                repository.add(file)
            backups.extend(list(Backup.objects.filter(uuid__in=uuids).distinct()))

        if not backups and not jobs:
            raise Exception('No backups or jobs provided to commit')
        elif backups and jobs:
            backups_to_commit = [str(job.backup) for job in jobs] + [str(backup) for backup in backups]
        elif not backups and jobs:
            backups_to_commit = [str(job.backup) for job in jobs]
        else:
            backups_to_commit = [str(backup) for backup in backups] if backups else []
        commit = repository.commit(
            f'Backup commit for backup jobs: {",".join(backups_to_commit)} on {timezone.now()}',
        )
        return commit

    @classmethod
    def rebuild_bctc_full(cls) -> None:
        """Rebuild the commit tree change cache for all backups."""
        for backup in cls.objects.all():
            backup.rebuild_bctc()

    def rebuild_bctc(self) -> None:
        """Rebuild the commit tree change cache for this backup."""
        from netbox_config_backup.models.repository import BackupCommitTreeChange

        commits = self.update_commit_tree(depth=None)
        # print(f'Validated {len(commits)}')
        pks = [commit.pk for commit in commits]
        orphan_bctcs = BackupCommitTreeChange.objects.filter(backup=self).exclude(pk__in=pks)
        orphan_commits = [bctc.commit for bctc in orphan_bctcs]

        if orphan_bctcs.count() > 0:
            deleted = orphan_bctcs.delete()
            # print(f'Deleted {deleted[0]} orphan commits')
        for oc in orphan_commits:
            if oc.changes.count() == 0:
                oc.delete()

    def update_commit_tree(self, commit: Optional[str] = None, depth: Optional[int] = 1) -> List[Any]:
        from netbox_config_backup.models.repository import (
            BackupCommit,
            BackupObject,
            BackupFile,
            BackupCommitTreeChange,
        )

        backupfiles = BackupFile.objects.filter(backup=self)

        if not commit:
            logs = repository.log(index='HEAD', depth=depth, uuid=self.uuid)
        else:
            logs = repository.log(index=commit, depth=1, uuid=self.uuid)

        commits = []
        for log in reversed(logs):
            commit = log.get('sha')
            if len(log.get('parents', [])) > 1:
                raise Exception('Not programmed to handle more then 1 parent')
            parent = log.get('parents', []).pop() if log.get('parents', []) else None
            time = log.get('time')
            try:
                bc = BackupCommit.objects.get(sha=commit)
            except BackupCommit.DoesNotExist:
                bc = BackupCommit(sha=commit, time=time)
                bc.full_clean()
                bc.save()

            for change in log.get('changes', []):
                change_data = {}
                uuid = None
                for key in ['old', 'new']:
                    sha = change.get(key, {}).get('sha', None)
                    file = change.get(key, {}).get('path', None)
                    if file is None:
                        # Continue to the next iteration without breaking
                        continue

                    uuid, type = file.split('.') if file is not None else (None, None)
                    if uuid is not None and str(uuid) != str(self.uuid):
                        # The UUID does not match the backup UUID
                        # Not the change associated with this commit so exit the inner loop and skip saving a BCTC
                        # for this change
                        break
                    try:
                        object = BackupObject.objects.get(sha=sha)
                    except BackupObject.DoesNotExist:
                        object = BackupObject.objects.create(sha=sha)

                    if backupfiles.filter(type=type).count() == 0:
                        backupfile = BackupFile(backup=self, type=type)
                        backupfile.full_clean()
                        backupfile.save()

                    change_data[key] = object
                else:
                    try:
                        bctc = BackupCommitTreeChange.objects.get(
                            backup=self,
                            file=backupfiles.get(type=type),
                            commit=bc,
                            type=change.get('type', None),
                            old=change_data.get('old', None),
                            new=change_data.get('new', None),
                        )
                    except BackupCommitTreeChange.DoesNotExist:
                        bctc = BackupCommitTreeChange(
                            backup=self,
                            file=backupfiles.get(type=type),
                            commit=bc,
                            type=change.get('type', None),
                            old=change_data.get('old', None),
                            new=change_data.get('new', None),
                        )
                        bctc.save()
                    commits.append(bctc)

        return commits

    @classmethod
    def get_repository_dir(cls) -> str:
        """Get the repository directory path.

        Returns:
            The path to the git repository directory
        """
        return GitBackup.get_repository_dir()
