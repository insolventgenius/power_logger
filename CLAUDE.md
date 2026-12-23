# Explaining things: be concrete, not vague

When explaining code, a system call, a library or hardware:

- **Name the actual thing.** Say which variable, which struct field, who writes it, who reads it, and when. "A blank space for the kernel to write its answer in" is too vague. "`poll()` writes into `gpio_watch.revents`, a 2-byte field in our own variable, before it returns" is concrete.
- **Say what kind of syntax it is** when that could be confused: a function argument, a struct field initializer, a declaration and so on. `pollfd gpio_watch{fd, POLLIN, 0};` creates a variable; it does not call a function.
- **Define a term the first time it is used**, or use a plain description instead.
- **Show the values before and after** when something is modified.
- **Answer the question asked first**, in the first sentence. If the question rests on a wrong assumption, say which one.
- **Don't present your own wording as a quote** from a header, manual or maintainer. When quoting documentation or source, say where it comes from.
