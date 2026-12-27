# The landing page

One page, used twice from the same files:

- **In the app**, at its main address (`frontend/src/landing.js`). Log in goes to `/dashboard`.
- **A public copy**, built here. It never talks to the app, and loads only its own files.

The folder's name has a space, so put it in quotes in a terminal and in scripts.

**What stays in `frontend/src`:** `landing.js`, which puts this page on the app's main address, and `landing.test.mjs`.
`landing.js` is app code: it uses the app's session check and addresses, and the app's build loads it. Moving it here
would make the two folders import each other, and take it out of the app's error check and test run, which cover only
`frontend/src`.

- **Build:** `node "Landing PAGE/build.mjs"` writes `Landing PAGE/dist`. It needs no packages.
- **Test:** `node --test "Landing PAGE"/*.test.mjs`. The frontend's tests run them too.
- **The owner's choices:** `OWNER` (name and link) and `SAYS_REAL_MONEY`, in `content.mjs`. Both are on.
- **Private data:** `check.mjs` runs on every build, and stops it if it sees something shaped like a private
  address, a key, an email address, an account id, a figure (money, a percentage or a large number) or a link
  other than this repo and its owner's profile. It looks for known shapes only, so it can miss things. **A person
  must read the page before it is published.**
- **Log in (public copy):** the page doesn't know the dashboard's address. Its owner can save it in their own browser.
- **Publishing:** merging never publishes. Someone runs the "Public page" workflow on `main` and types `publish`.
  GitHub Pages is off until the owner turns it on, and publishing needs the owner's OK each time.
