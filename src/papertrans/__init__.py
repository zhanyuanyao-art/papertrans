"""papertrans: translate academic PDFs and scanned books into bilingual documents."""

__version__ = "0.1.0"


def main(argv=None):
    from .cli import main as _main

    return _main(argv)


def __getattr__(name):  # lazy: importing the package must stay cheap for `--version` and `doctor`
    if name in ("Options", "run_job"):
        from . import pipeline

        return getattr(pipeline, name)
    raise AttributeError(name)


__all__ = ["main", "Options", "run_job", "__version__"]
