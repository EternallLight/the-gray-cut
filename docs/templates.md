# How to add a template

A template says which tracks a new project starts with and which kinds of files it takes.
It is one small JSON file in `src/graycut/templates/`.

1. Copy `blank.json` and give the copy a new name, for example `interview.json`.
2. Change the fields:

   | Field | What to write |
   |---|---|
   | `version` | Always `1`. |
   | `name` | The name on the switch in the New Project window. |
   | `description` | One sentence. The window shows it under the switch. |
   | `files` | The kinds of files the project takes: `talking_head`, `script`, `screencast`, `motion_graphics`, `intro`, `audio`, `video`. Put `video` or `screencast` in the list. Without `talking_head`, the app hides the script and talking-head tools. The media list shows file groups only for the kinds in the list and for files that are already there. |
   | `tracks` | The starting tracks. List video tracks from bottom to top and audio tracks from top to bottom. Each has an `id`, a `kind` (`video` or `audio`) and a `name`. `gain_db` is the starting volume, from -60 to 12. You can leave it out. |

3. Build the app again with `scripts/make-app.sh`. The template is now on the switch.

## Track ids

The app puts some files on a track by its id:

| Id | What goes there |
|---|---|
| `v1`, `a1` | The picture and the voice of the talking head. |
| `v2`, `a3` | The picture and the sound of screencasts. |
| `v3`, `a2` | The picture and the sound of motion graphics. |

If your template takes one of these kinds of files, keep its tracks. If it does not, use the ids for anything you like.
Every id can be used only once.

## Good to know

- A project keeps its own copy of the template, `template.json` in the project folder. If you change a template later, old projects stay as they are.
- Do not change the tracks in `screencast-tutorial.json`. Screencast tutorial projects have no copy, so they would change too.
- If the app cannot read a template file, the switch leaves it out. Check the commas and the quotes.
- If the tracks or the kinds of files are wrong, the new project does not open and says why.
