from setuptools import find_packages, setup

from pg_shmemviz import __version__


setup(
    name="pg-shmemviz",
    version=__version__,
    description="PostgreSQL shared-memory snapshot visualizer",
    license="GPL-2.0-or-later",
    classifiers=[
        "License :: OSI Approved :: GNU General Public License v2 or later (GPLv2+)"
    ],
    packages=find_packages(),
    package_data={"pg_shmemviz": ["viewer/*"]},
    scripts=["bin/pg_shmemviz"],
    python_requires=">=3.7",
)

