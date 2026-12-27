# The landing page

A page that shows the project. It stands alone: the app doesn't use it, and it uses nothing from the app. It never
talks to the app, and loads only its own files.

**Open it on this Mac**, without the app, from the repo's folder:

```bash
node "Landing PAGE/open.mjs"
```

It builds the page and opens it in your browser. Nobody else on the network can reach it. Press Ctrl+C to stop.

The folder's name has a space, so put it in quotes in a terminal and in scripts.

- **Build:** `node "Landing PAGE/build.mjs"` writes `Landing PAGE/dist`. It needs no packages.
- **Test:** `node --test "Landing PAGE"/*.test.mjs`. GitHub runs these on every pull request (`ci.yml`).
- **The owner's choices:** `OWNER` (name and link) and `SAYS_REAL_MONEY`, in `content.mjs`. Both are on.
- **Private data:** `check.mjs` runs on every build, and stops it if it sees something shaped like a private
  address, a key, an email address, an account id, a figure (money, a percentage or a large number) or a link
  other than this repo and its owner's profile. It looks for known shapes only, so it can miss things. **A person
  must read the page before it is published.**
- **Log in:** the page doesn't know the dashboard's address, so it says "Private dashboard". Its owner can save the
  address in their own browser.
- **Publishing:** nothing publishes it, and GitHub Pages is off. The workflow comes in its own PR, and will publish
  only when someone starts it by hand on `main` and types `publish`. That needs the owner's OK.
