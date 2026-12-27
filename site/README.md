# The landing page

One page, used twice from the same files:

- **In the app**, at its main address (`frontend/src/landing.js`). Log in goes to `/dashboard`.
- **A public copy**, built here. It never talks to the app, and loads only its own files.

- **Build:** `node site/build.mjs` writes `site/dist`. It needs no packages.
- **Test:** `node --test site/*.test.mjs`. The frontend's tests run them too.
- **The owner's choices:** `OWNER` (name and link) and `SAYS_REAL_MONEY`, in `content.mjs`. Both are on.
- **Private data:** `check.mjs` runs on every build, and stops it if it sees something shaped like a private
  address, a key, an email address, an account id, a figure (money, a percentage or a large number) or a link
  other than this repo and its owner's profile. It looks for known shapes only, so it can miss things. **A person
  must read the page before it is published.**
- **Log in (public copy):** the page doesn't know the dashboard's address. Its owner can save it in their own browser.
- **Publishing:** nothing publishes it yet, and GitHub Pages is off. The workflow comes in its own PR, and will
  publish only when someone starts it by hand on `main` and types `publish`.
