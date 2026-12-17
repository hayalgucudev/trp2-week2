from .server import main
import sys

if len(sys.argv) > 1 and sys.argv[1] == "export":
    from . import stage
    out = stage.export_to_repo(force=True)
    print(out)
else:
    main()
