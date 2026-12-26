"""Public project and file contracts shared by context facets and GitLab operations."""

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator


class Args(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(pattern=r'^(?:[1-9][0-9]*|[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*)$',
                            max_length=512, strict=True)

    @field_validator('project_id', mode='before')
    @classmethod
    def numeric_project_id(cls, value):
        # A numeric project id is unambiguous; models pass it as a JSON number.
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

    @field_validator('project_id')
    @classmethod
    def safe_project_selector(cls, value):
        if any(part in {'.', '..'} for part in value.split('/')):
            raise ValueError('Use an exact project name or namespace path without traversal.')
        return value


class RepositoryFile(Args):
    ref: str = Field(min_length=1, max_length=1024)
    file_path: str = Field(min_length=1, max_length=4096)

    @field_validator('file_path')
    @classmethod
    def repository_path(cls, value):
        if any(part in {'', '.', '..'} for part in value.split('/')) or '\\' in value:
            raise ValueError('Use a repository-relative file path without traversal.')
        return value


class FileRange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_line: int = Field(ge=1, strict=True)
    end_line: int = Field(ge=1, strict=True)

    @model_validator(mode='after')
    def ordered(self):
        if self.end_line < self.start_line:
            raise ValueError('end_line must not precede start_line.')
        return self


class File(RepositoryFile):
    # Large source files cannot cross one model result. A caller may request an
    # inclusive line range and continue from next_arguments without guessing.
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    ranges: list[FileRange] | None = Field(default=None, min_length=1, max_length=16,
        description='Up to 16 ordered, non-overlapping inclusive ranges at an exact commit SHA.')

    @model_validator(mode='after')
    def ordered_line_range(self):
        if self.ranges is not None:
            if {'start_line', 'end_line'} & self.model_fields_set:
                raise ValueError('ranges cannot be combined with start_line or end_line.')
            if re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', self.ref) is None:
                raise ValueError('ranges require an exact commit SHA.')
            if any(a.end_line >= b.start_line for a, b in zip(self.ranges, self.ranges[1:])):
                raise ValueError('ranges must be ordered and non-overlapping.')
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError('end_line must not precede start_line.')
        return self

    @model_serializer(mode='wrap')
    def serialize(self, handler):
        value = handler(self)
        if self.ranges is None:
            value.pop('ranges', None)
        else:
            value.pop('start_line', None)
            value.pop('end_line', None)
        return value
