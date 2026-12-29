from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Union

from dateutil import tz
from dateutil.parser import parse as parse_date
from requests import HTTPError

from hyp3_sdk.exceptions import HyP3SDKError
from hyp3_sdk.util import download_file, get_tqdm_progress_bar


def _reverse_prefix_expansion(prefix: str, name: str | None, job_id: str | None) -> str:
    """Reverse the parameter expansion of `bucket_prefix` done by the HyP3 API for resubmission.

    When submitting jobs to HyP3, any `'{name}'` and/or `'{job_id}'` sub-strings in `job.bucket_prefix` are replaced by
    `job.name` and `job.job_id`, respectively. This happens immediately in the API, so job doesn't preserve the
    unescaped string and when re-submitting, we need to reverse this expansion or, for example, job files could end up
    under the old job's prefix.
    Args:
        prefix: An expanded bucket prefix.
        name: The job name.
        job_id: The job ID.

    Returns:
        An un-expanded bucket prefix.
    """
    if job_id:
        prefix = prefix.replace(job_id, '{job_id}')
    if name:
        prefix = prefix.replace(name, '{name}')
    return prefix


class Job:
    _attributes_for_resubmit = {'name', 'bucket', 'bucket_prefix', 'job_parameters', 'job_type'}

    def __init__(
        self,
        job_type: str,
        job_id: str,
        request_time: datetime,
        status_code: str,
        user_id: str,
        name: str | None = None,
        bucket: str | None = None,
        bucket_prefix: str | None = None,
        job_parameters: dict | None = None,
        files: list | None = None,
        logs: list | None = None,
        browse_images: list | None = None,
        thumbnail_images: list | None = None,
        expiration_time: datetime | None = None,
        processing_times: list[float] | None = None,
        credit_cost: float | None = None,
        priority: int | None = None,
    ):
        self.job_id = job_id
        self.job_type = job_type
        self.request_time = request_time
        self.status_code = status_code
        self.user_id = user_id
        self.name = name
        self.bucket = bucket
        self.bucket_prefix = bucket_prefix
        self.job_parameters = job_parameters
        self.files = files
        self.logs = logs
        self.browse_images = browse_images
        self.thumbnail_images = thumbnail_images
        self.expiration_time = expiration_time
        self.processing_times = processing_times
        self.credit_cost = credit_cost
        self.priority = priority

    def __repr__(self):
        return f'Job.from_dict({self.to_dict()})'

    def __str__(self):
        return f'HyP3 {self.job_type} job {self.job_id}'

    def __eq__(self, other):
        return self.__dict__ == other.__dict__

    @staticmethod
    def from_dict(input_dict: dict):
        expiration_time = parse_date(input_dict['expiration_time']) if input_dict.get('expiration_time') else None
        return Job(
            job_type=input_dict['job_type'],
            job_id=input_dict['job_id'],
            request_time=parse_date(input_dict['request_time']),
            status_code=input_dict['status_code'],
            user_id=input_dict['user_id'],
            name=input_dict.get('name'),
            bucket=input_dict.get('bucket'),
            bucket_prefix=input_dict.get('bucket_prefix'),
            job_parameters=input_dict.get('job_parameters'),
            files=input_dict.get('files'),
            logs=input_dict.get('logs'),
            browse_images=input_dict.get('browse_images'),
            thumbnail_images=input_dict.get('thumbnail_images'),
            expiration_time=expiration_time,
            processing_times=input_dict.get('processing_times'),
            credit_cost=input_dict.get('credit_cost'),
            priority=input_dict.get('priority'),
        )

    def to_dict(self, for_resubmit: bool = False):
        job_dict = {}
        if for_resubmit:
            keys_to_process = Job._attributes_for_resubmit
        else:
            keys_to_process = set(vars(self).keys())

        for key in keys_to_process:
            value = self.__getattribute__(key)
            if value is not None:
                if isinstance(value, datetime):
                    job_dict[key] = value.isoformat(timespec='seconds')
                else:
                    job_dict[key] = value

        if for_resubmit and job_dict.get('bucket_prefix'):
            job_dict['bucket_prefix'] = _reverse_prefix_expansion(job_dict['bucket_prefix'], self.name, self.job_id)

        return job_dict

    def succeeded(self) -> bool:
        return self.status_code == 'SUCCEEDED'

    def failed(self) -> bool:
        return self.status_code == 'FAILED'

    def complete(self) -> bool:
        return self.succeeded() or self.failed()

    def pending(self) -> bool:
        return self.status_code == 'PENDING'

    def running(self) -> bool:
        return self.status_code == 'RUNNING'

    def expired(self) -> bool:
        return self.expiration_time is not None and datetime.now(tz.UTC) >= self.expiration_time

    def download_files(
        self, location: Path | str = '.', create: bool = True, skip_existing: bool = False
    ) -> list[Path]:
        """Args:
            location: Directory location to put files into
            create: Create `location` if it does not point to an existing directory
            skip_existing: Reuse existing files without checking their contents or downloading them again

        Returns: list of paths to downloaded or reused files
        """
        location = Path(location)

        if not self.succeeded():
            raise HyP3SDKError(f'Only succeeded jobs can be downloaded; job is {self.status_code}.')
        if self.expired():
            assert self.expiration_time is not None
            raise HyP3SDKError(
                f'Expired jobs cannot be downloaded; job expired {self.expiration_time.isoformat(timespec="seconds")}.'
            )

        if create:
            location.mkdir(parents=True, exist_ok=True)
        elif not location.is_dir():
            raise NotADirectoryError(str(location))

        assert self.files is not None

        downloaded_files = []
        for file in self.files:
            download_url = file['url']
            filename = location / file['filename']
            if skip_existing and filename.is_file():
                downloaded_files.append(filename)
                continue
            try:
                downloaded_files.append(download_file(download_url, filename, chunk_size=10485760))
            except HTTPError:
                raise HyP3SDKError(f'Unable to download file: {download_url}')
        return downloaded_files


class Batch(Sequence):
    def __init__(self, jobs: list[Job] | None = None):
        if jobs is None:
            jobs = []
        self.jobs = jobs

    def __add__(self, other: Union[Job, 'Batch']):
        if isinstance(other, Batch):
            return Batch(self.jobs + other.jobs)
        elif isinstance(other, Job):
            return Batch(self.jobs + [other])
        else:
            raise TypeError(f"unsupported operand type(s) for +: '{type(self)}' and '{type(other)}'")

    def __iadd__(self, other: Union[Job, 'Batch']):
        if isinstance(other, Batch):
            self.jobs += other.jobs
        elif isinstance(other, Job):
            self.jobs += [other]
        else:
            raise TypeError(f"unsupported operand type(s) for +=: '{type(self)}' and '{type(other)}'")
        return self

    def __iter__(self):
        return iter(self.jobs)

    def __len__(self):
        return len(self.jobs)

    def __contains__(self, job: object):
        return job in self.jobs

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Batch):
            raise TypeError('`__eq__` can only compare a Batch object with another Batch object.')
        return self.jobs == other.jobs

    def __delitem__(self, job: int):
        self.jobs.pop(job)
        return self

    def __getitem__(self, index: int | slice):
        if isinstance(index, slice):
            return Batch(self.jobs[index])
        return self.jobs[index]

    def __setitem__(self, index: int, job: Job):
        self.jobs[index] = job
        return self

    def __repr__(self):
        reprs = ', '.join([job.__repr__() for job in self.jobs])
        return f'Batch([{reprs}])'

    def __str__(self):
        count = self._count_statuses()
        return (
            f'{len(self)} HyP3 Jobs: '
            f'{count["SUCCEEDED"]} succeeded, '
            f'{count["FAILED"]} failed, '
            f'{count["RUNNING"]} running, '
            f'{count["PENDING"]} pending.'
        )

    def _count_statuses(self):
        return Counter([job.status_code for job in self.jobs])

    def complete(self) -> bool:
        """Returns: True if all jobs are complete, otherwise returns False"""
        for job in self.jobs:
            if not job.complete():
                return False
        return True

    def succeeded(self) -> bool:
        """Returns: True if all jobs have succeeded, otherwise returns False"""
        for job in self.jobs:
            if not job.succeeded():
                return False
        return True

    def download_files(
        self, location: Path | str = '.', create: bool = True, skip_existing: bool = False
    ) -> list[Path]:
        """Args:
            location: Directory location to put files into
            create: Create `location` if it does not point to an existing directory
            skip_existing: Reuse existing files without checking their contents or downloading them again

        Returns: list of paths to downloaded or reused files
        """
        downloaded_files = []
        tqdm = get_tqdm_progress_bar()
        for job in tqdm(self.jobs):
            try:
                downloaded_files.extend(job.download_files(location, create, skip_existing=skip_existing))
            except HyP3SDKError as e:
                print(f'Warning: {e} Skipping download for {job}.')
        return downloaded_files

    def any_expired(self) -> bool:
        """Check succeeded jobs for expiration"""
        for job in self.jobs:
            try:
                if job.expired():
                    return True
            except HyP3SDKError:
                continue
        return False

    def filter_jobs(
        self,
        succeeded: bool = True,
        pending: bool = True,
        running: bool = True,
        failed: bool = False,
        include_expired: bool = True,
    ) -> 'Batch':
        """Filter jobs by status. By default, only succeeded, pending,
        and still running jobs will be in the returned batch.

        Args:
            succeeded: Include all succeeded jobs
            pending: Include all pending jobs
            running: Include all running jobs
            failed: Include all failed jobs
            include_expired: Include expired jobs in the result


        Returns:
             batch: A batch object containing jobs matching all the selected statuses
        """
        filtered_jobs = []

        for job in self.jobs:
            if job.succeeded() and succeeded:
                if include_expired or not job.expired():
                    filtered_jobs.append(job)

            elif job.running() and running:
                filtered_jobs.append(job)

            elif job.pending() and pending:
                filtered_jobs.append(job)

            elif job.failed() and failed:
                filtered_jobs.append(job)

        return Batch(filtered_jobs)

    def total_credit_cost(self):
        return sum(job.credit_cost for job in self.jobs if job.credit_cost is not None)
