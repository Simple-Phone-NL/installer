## Installation

### 1. Install Python (only if its not already installed)
Download Python 3.8+ from https://www.python.org/downloads/ and install. 

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```

## Usage

### Starting the GUI
```bash
python main_gui.py
```

### Starting the command line version
```bash
python installer.py
```

## Download login

The flash files (`splash.img`, `recovery.img`, `software.zip`) on
`updates.simplephone.nl` can be protected with a username and password. Both
programs look for the login in this order:

1. The environment variables `SIMPLEOTA_PARTS_USER` and `SIMPLEOTA_PARTS_PASS`
   (both must be set).
2. Windows Credential Manager, under the name `SimpleOTA parts`.
3. If neither has a login and the server asks for one, the program asks you.

A login you enter is stored in Windows Credential Manager only after the server
has accepted it. Never put the login in the code, in a file in this folder or
in a URL.

### Changing the login

- **GUI:** click **Change Download Login**. This works once the server asks for
  a login; until then a new login cannot be verified and nothing is changed.
- **installer.py:** if the stored login is rejected, the program asks for a new
  one. You can also change it with the button in the GUI; both programs use the
  same stored login.
- **Removing it:** open Windows Credential Manager, choose Windows Credentials
  and remove `SimpleOTA parts`.

If the environment variables are set, they are always used first. Change or
remove them there.

## New files

Each time a program starts, it checks whether the server has new flash files and
tells you if so. Nothing is downloaded until you choose to. A file counts as new
if it is missing from `downloads`, has a different size, or has a newer
`Last-Modified` date on the server. Without a connection the program still works.

When you publish a file, make sure its date on the server is the current date.
A file with the same size and an old date is not recognised as new.

## Tests

```bash
python -m unittest discover tests
```

The tests use a local server and a temporary, in-memory password store.
