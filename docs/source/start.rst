Quick Start
===========

.. todo::
    Write brief description about the possible ways for using the tool e.g. CLI, GUI and
    importing in Python.

*Supply-Framework is provided as a Python package and a command-line utility.
The command-line utility aims to make some of the commonly used functionality 
available without needing to use Python code, see :doc:`usage/index` for details.*

Supply-Framework can be installed from pip, conda-forge or **pipx
(when using as a command-line utility).**

Pip
---
Installing through pip is easy and can be done in one command:
``pip install supply``

conda-forge
-----------
Installing through conda-forge is easy and can be done in one command:
``conda install supply -c conda-forge``

Pipx
----

.. todo::
    Does Supply-Framework support being installed with
    `Pipx <https://pipx.pypa.io/stable/>`__?

`Pipx <https://pipx.pypa.io/stable/>`__ is the recommended way to use supply as a utility.
It handles installing the tool in its own container, and makes it easy to access from a terminal.

First install pipx into your default Python environment using pip or conda, see
`Pipx's installation instructions <https://pipx.pypa.io/latest/how-to/install-pipx.html>`__ for more details.

Once pipx is installed and setup supply can be installed using ``pipx install supply``,
this should make it available in command-line anywhere using ``supply ...``.

.. seealso::
    `Pipx Getting started <https://pipx.pypa.io/latest/tutorial/getting-started.html>`__ for
    more information about using pipx.

Usage
-----

.. todo::
    Does Supply-Framework have a CLI or GUI?

More details can be found in :doc:`usage/index`.

Python
^^^^^^

.. todo::
    Does Supply-Framework have a suggested alias?

When using Supply-Framework functionality within Python:

.. code:: python

    import supply

The :doc:`usage/index` contains :doc:`tutorial` and :doc:`_generated/examples/index`,
which explain available functionality. For a detailed look at the
package API see :doc:`api`.
