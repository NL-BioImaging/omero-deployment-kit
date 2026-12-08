#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Crops rectangular ROIs out of images.

Annotated mode: one new dataset per source image, with full provenance
(MapAnnotations on each crop + CSV on the dataset).

Blind mode: all crops across all source images pooled into one dataset,
shuffled and renamed with random adjective_noun tokens. Unblinding key
CSV is returned as a script output and attached to the runner's
persistent `blind_crop_keys` dataset.
"""

import csv
import datetime
import os
import random
import shutil
import tempfile

import omero
import omero.constants
import omero.scripts as scripts
import omero.util.script_utils as script_utils
from omero.gateway import BlitzGateway, MapAnnotationWrapper
from omero.model import PixelsI
from omero.rtypes import rlong, robject, rstring, unwrap
from omero.util.tiles import RPSTileLoop, TileLoopIteration


_ADJECTIVES = [
    "amber", "azure", "bold", "brave", "bright", "calm", "cheerful", "clever",
    "cosmic", "crimson", "crisp", "daring", "deep", "dense", "eager",
    "elegant", "ethereal", "fiery", "fluid", "fresh", "gentle", "glossy",
    "golden", "graceful", "humble", "icy", "jade", "jolly", "keen", "lively",
    "lucid", "mellow", "misty", "modest", "nimble", "noble", "placid",
    "prime", "quick", "quiet", "rapid", "raven", "rustic", "serene", "silent",
    "silver", "smooth", "solid", "swift", "tender",
]
_NOUNS = [
    "acorn", "anchor", "atlas", "beacon", "breeze", "cedar", "cipher",
    "cliff", "clover", "comet", "compass", "coral", "crater", "crystal",
    "dahlia", "dawn", "delta", "dune", "ember", "fern", "fjord", "forest",
    "galaxy", "glade", "grove", "harbor", "horizon", "iris", "lantern",
    "lotus", "maple", "marsh", "meadow", "moon", "nebula", "oak", "oasis",
    "orbit", "orchid", "pebble", "pine", "prairie", "quartz", "ridge",
    "river", "saffron", "sage", "slate", "willow", "zephyr",
]
_MAX_BLIND_NAMES = len(_ADJECTIVES) * len(_NOUNS)  # 2500


def generate_blind_names(n, rng=None):
    if n > _MAX_BLIND_NAMES:
        raise ValueError(
            "Blind mode supports up to %d crops per run (requested %d)."
            % (_MAX_BLIND_NAMES, n)
        )
    rng = rng or random.Random()
    pool = ["%s_%s" % (a, no) for a in _ADJECTIVES for no in _NOUNS]
    rng.shuffle(pool)
    return pool[:n]


def crop_roi(conn, source, name, description, x, y, w, h, z1, z2, t1, t2,
             tile_size):
    pixels_service = conn.getPixelsService()
    query_service = conn.getQueryService()
    primary_pixels = source.getPrimaryPixels()

    # Re-fetch PixelsType by name — passing the gateway wrapper trips
    # createImage's argument validator.
    pt_name = unwrap(primary_pixels.getPixelsType().getValue())
    pixels_type = query_service.findByQuery(
        "from PixelsType as p where p.value='%s'" % pt_name, None
    )

    size_c = source.getSizeC()
    out_size_z = z2 - z1 + 1
    out_size_t = t2 - t1 + 1

    iid = pixels_service.createImage(
        w, h, out_size_z, out_size_t,
        list(range(size_c)),
        pixels_type,
        name, description,
        conn.SERVICE_OPTS,
    )
    new_image = conn.getObject("Image", iid)
    pid = new_image.getPixelsId()

    src_rps = conn.c.sf.createRawPixelsStore()
    try:
        src_rps.setPixelsId(primary_pixels.getId(), True, conn.SERVICE_OPTS)
        # Pyramidal mosaics default to a lower level; reading from it and
        # pasting at full-res coordinates stitches into noise.
        levels = src_rps.getResolutionLevels()
        if levels > 1:
            src_rps.setResolutionLevel(levels - 1)

        # The destination ROMIO buffer only accepts full-width writes
        # ("ROMIO pixel buffer only supports full row writes"), so we walk
        # the output in horizontal strips of `tile_size` rows rather than
        # square tiles. Source reads stay partial — pyramidal reads support
        # arbitrary sub-regions.
        class Iteration(TileLoopIteration):
            def run(self, data, out_z, c, out_t, tx, ty, tw, th, tile_count):
                tile = src_rps.getTile(
                    z1 + out_z, c, t1 + out_t, x + tx, y + ty, tw, th
                )
                data.setTile(tile, out_z, c, out_t, tx, ty, tw, th)

        RPSTileLoop(conn.c.sf, PixelsI(pid, False)).forEachTile(
            w, tile_size, Iteration()
        )
    finally:
        src_rps.close()

    return new_image


def get_rectangles(conn, image_id):
    rois = []
    for roi in conn.getRoiService().findByImage(image_id, None).rois:
        rect = None
        z_indexes, t_indexes = [], []
        label = unwrap(roi.getName()) or ""
        roi_id = roi.getId().getValue()

        for shape in roi.copyShapes():
            if not isinstance(shape, omero.model.RectangleI):
                continue
            the_t = unwrap(shape.getTheT())
            the_z = unwrap(shape.getTheZ())
            if the_t is not None:
                t_indexes.append(the_t)
            if the_z is not None:
                z_indexes.append(the_z)
            if not label:
                label = unwrap(shape.getTextValue()) or ""
            rect = {
                "x": int(shape.getX().getValue()),
                "y": int(shape.getY().getValue()),
                "w": int(shape.getWidth().getValue()),
                "h": int(shape.getHeight().getValue()),
            }

        if rect is not None:
            rois.append({
                "roi_id": roi_id,
                "label": label,
                "x": rect["x"], "y": rect["y"], "w": rect["w"], "h": rect["h"],
                "z_start": min(z_indexes) if z_indexes else None,
                "z_end": max(z_indexes) if z_indexes else None,
                "t_start": min(t_indexes) if t_indexes else None,
                "t_end": max(t_indexes) if t_indexes else None,
            })

    return rois


def clamp_rois_to_image(rois, img_w, img_h):
    kept, dropped = [], []
    for r in rois:
        x2 = min(r["x"] + r["w"], img_w)
        y2 = min(r["y"] + r["h"], img_h)
        r["x"] = max(r["x"], 0)
        r["y"] = max(r["y"], 0)
        r["w"] = x2 - r["x"]
        r["h"] = y2 - r["y"]
        (kept if r["w"] > 0 and r["h"] > 0 else dropped).append(r)
    return kept, dropped


def roi_zt_range(r, image):
    z1 = r["z_start"] if r["z_start"] is not None else 0
    z2 = r["z_end"] if r["z_end"] is not None else image.getSizeZ() - 1
    t1 = r["t_start"] if r["t_start"] is not None else 0
    t2 = r["t_end"] if r["t_end"] is not None else image.getSizeT() - 1
    return z1, z2, t1, t2


def attach_map_annotation(conn, obj, kv_pairs):
    map_ann = MapAnnotationWrapper(conn)
    map_ann.setNs(omero.constants.metadata.NSCLIENTMAPANNOTATION)
    map_ann.setValue(kv_pairs)
    map_ann.save()
    obj.linkAnnotation(map_ann)


def write_csv_tempfile(filename, header, rows):
    tmp_dir = tempfile.mkdtemp()
    path = os.path.join(tmp_dir, filename)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path, tmp_dir


def make_dataset(conn, name, description):
    ds = omero.model.DatasetI()
    ds.name = rstring(name)
    ds.description = rstring(description)
    ds = conn.getUpdateService().saveAndReturnObject(ds)
    return conn.getObject("Dataset", ds.id.val)


def link_image_to_dataset(conn, image_id, dataset_id):
    link = omero.model.DatasetImageLinkI()
    link.parent = omero.model.DatasetI(dataset_id, False)
    link.child = omero.model.ImageI(image_id, False)
    conn.getUpdateService().saveObject(link)


def link_dataset_to_project(conn, dataset_id, project):
    if project is None or not project.canLink():
        return
    link = omero.model.ProjectDatasetLinkI()
    link.parent = omero.model.ProjectI(project.getId(), False)
    link.child = omero.model.DatasetI(dataset_id, False)
    conn.getUpdateService().saveAndReturnObject(link)


def apply_source_rendering(conn, source_image, new_image_ids):
    conn.getRenderingSettingsService().applySettingsToSet(
        source_image.getPrimaryPixels().getId(), "Image", new_image_ids
    )


def _user_owns_dataset_named(conn, name):
    me = conn.getUser().getOmeName()
    return any(d.getOwnerOmeName() == me
               for d in conn.getObjects("Dataset", attributes={"name": name}))


def resolve_blind_dataset_name(conn, base):
    if _user_owns_dataset_named(conn, base):
        return "%s_%s" % (base, datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    return base


def get_or_create_key_dataset(conn, name="blind_crop_keys"):
    me = conn.getUser().getOmeName()
    for d in conn.getObjects("Dataset", attributes={"name": name}):
        if d.getOwnerOmeName() == me:
            return d
    return make_dataset(
        conn, name, "Unblinding keys for runs of extract_annotations.py"
    )


def crop_rois_for_image(conn, image, tile_size):
    img_w, img_h = image.getSizeX(), image.getSizeY()
    image_name = os.path.basename(image.getName())
    image_id = image.getId()

    rois, dropped = clamp_rois_to_image(get_rectangles(conn, image_id),
                                        img_w, img_h)
    if dropped:
        print("  Skipped %d ROI(s) outside image bounds: %s"
              % (len(dropped), [r["roi_id"] for r in dropped]))
    if not rois:
        return []

    results = []
    for r in rois:
        z1, z2, t1, t2 = roi_zt_range(r, image)
        name = ("%s_%d" % (r["label"], r["roi_id"])
                if r["label"] else str(r["roi_id"]))
        description = (
            "Cropped from image:\n  Name: %s\n  Image ID: %d"
            "\n  x: %d  y: %d\n  label: %s\n  roi_id: %d"
            % (image_name, image_id, r["x"], r["y"], r["label"], r["roi_id"])
        )
        print("  ROI %d '%s': x=%d y=%d w=%d h=%d z=%d-%d t=%d-%d"
              % (r["roi_id"], r["label"], r["x"], r["y"], r["w"], r["h"],
                 z1, z2, t1, t2))
        new_image = crop_roi(
            conn, image, name, description,
            r["x"], r["y"], r["w"], r["h"],
            z1, z2, t1, t2, tile_size,
        )
        results.append((r, new_image))

    return results


def run_annotated_mode(conn, images, tile_size):
    total_new = 0
    created_datasets = []

    for image in images:
        image_name = os.path.basename(image.getName())
        image_id = image.getId()
        print("Processing image", image_id, image_name)

        results = crop_rois_for_image(conn, image, tile_size)
        if not results:
            continue

        new_ids = []
        for roi_info, new_image in results:
            attach_map_annotation(conn, new_image, [
                ["label", roi_info["label"]],
                ["roi_id", str(roi_info["roi_id"])],
            ])
            new_ids.append(new_image.getId())

        apply_source_rendering(conn, image, new_ids)

        parent_dataset = image.getParent()
        parent_project = parent_dataset.getParent() if parent_dataset else None
        dataset = make_dataset(
            conn,
            "annotations_%s" % image_name,
            "Cropped ROIs from image: %s (Image ID: %d)" % (image_name, image_id),
        )
        for iid in new_ids:
            link_image_to_dataset(conn, iid, dataset.getId())
        link_dataset_to_project(conn, dataset.getId(), parent_project)

        rows = [[
            r["roi_id"], r["label"], r["x"], r["y"], r["w"], r["h"],
            "" if r["z_start"] is None else r["z_start"],
            "" if r["z_end"] is None else r["z_end"],
            "" if r["t_start"] is None else r["t_start"],
            "" if r["t_end"] is None else r["t_end"],
        ] for r, _ in results]
        csv_path, tmp_dir = write_csv_tempfile(
            "rois_%s.csv" % os.path.splitext(image_name)[0],
            ["roi_id", "label", "x", "y", "width", "height",
             "z_start", "z_end", "t_start", "t_end"],
            rows,
        )
        dataset.linkAnnotation(
            conn.createFileAnnfromLocalFile(csv_path, mimetype="text/csv")
        )
        shutil.rmtree(tmp_dir)

        created_datasets.append(dataset)
        total_new += len(new_ids)

    if total_new == 0:
        return None, None, "No images created."

    message = "Created %d new image%s in %d dataset%s." % (
        total_new, "s" if total_new != 1 else "",
        len(created_datasets), "s" if len(created_datasets) != 1 else "",
    )
    return created_datasets[0]._obj, None, message


def run_blind_mode(conn, images, tile_size, requested_name):
    plan = []
    for image in images:
        rois, dropped = clamp_rois_to_image(
            get_rectangles(conn, image.getId()),
            image.getSizeX(), image.getSizeY(),
        )
        if dropped:
            print("Image %d: skipped %d out-of-bounds ROI(s)"
                  % (image.getId(), len(dropped)))
        for r in rois:
            plan.append((image, r))

    if not plan:
        return None, None, "No rectangle ROIs found."

    rng = random.Random()
    rng.shuffle(plan)
    blind_names = generate_blind_names(len(plan), rng=rng)

    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dataset_name = resolve_blind_dataset_name(conn, requested_name)
    n_sources = len({im.getId() for im, _ in plan})
    dataset = make_dataset(
        conn, dataset_name,
        "Blinded crops pooled from %d source image(s) at %s"
        % (n_sources, stamp),
    )

    unblinding_rows = []
    sources = {}
    crops_by_source = {}
    for (image, r), blind_name in zip(plan, blind_names):
        z1, z2, t1, t2 = roi_zt_range(r, image)
        print("  %s  <-  image %d roi %d"
              % (blind_name, image.getId(), r["roi_id"]))

        new_image = crop_roi(
            conn, image, blind_name, "",
            r["x"], r["y"], r["w"], r["h"],
            z1, z2, t1, t2, tile_size,
        )
        link_image_to_dataset(conn, new_image.getId(), dataset.getId())
        sources[image.getId()] = image
        crops_by_source.setdefault(image.getId(), []).append(new_image.getId())

        unblinding_rows.append({
            "source_image_name": os.path.basename(image.getName()),
            "source_image_id": image.getId(),
            "source_roi_id": r["roi_id"],
            "source_roi_label": r["label"],
            "blind_name": blind_name,
            "x": r["x"], "y": r["y"],
            "width": r["w"], "height": r["h"],
            "z_start": r["z_start"], "z_end": r["z_end"],
            "t_start": r["t_start"], "t_end": r["t_end"],
        })

    for sid, ids in crops_by_source.items():
        apply_source_rendering(conn, sources[sid], ids)

    unblinding_rows.sort(key=lambda r: (r["source_image_name"],
                                        r["source_image_id"],
                                        r["x"], r["y"]))
    header = ["source_image_name", "source_image_id",
              "source_roi_id", "source_roi_label", "blind_name",
              "x", "y", "width", "height",
              "z_start", "z_end", "t_start", "t_end"]
    rows = [[r[k] if r[k] is not None else "" for k in header]
            for r in unblinding_rows]

    csv_path, tmp_dir = write_csv_tempfile(
        "unblinding_key_%s_%s.csv" % (dataset_name, stamp), header, rows,
    )
    key_ann = conn.createFileAnnfromLocalFile(csv_path, mimetype="text/csv")

    key_dataset = get_or_create_key_dataset(conn)
    key_dataset.linkAnnotation(
        conn.createFileAnnfromLocalFile(csv_path, mimetype="text/csv")
    )
    shutil.rmtree(tmp_dir)

    message = (
        "Blinded %d crop%s from %d source image%s into dataset '%s'. "
        "Unblinding key attached to this job's output and to the "
        "'%s' dataset."
        % (len(plan), "s" if len(plan) != 1 else "",
           n_sources, "s" if n_sources != 1 else "",
           dataset_name, key_dataset.getName())
    )
    return dataset._obj, key_ann._obj, message


def collect_images(conn, parameter_map):
    data_type = parameter_map["Data_Type"]
    objects, _ = script_utils.get_objects(conn, parameter_map)
    if not objects:
        return []
    images = (objects if data_type == "Image"
              else [child for ds in objects for child in ds.listChildren()])
    return [img for img in images if img.getROICount("Rectangle") > 0]


def run_script():
    client = scripts.client(
        "extract_annotations.py",
        """Crops rectangular ROIs out of images.

Annotated mode: one dataset per source image with full provenance
(label + roi_id MapAnnotations, CSV of all ROIs).

Blind mode: all crops pooled into one dataset with random adjective_noun
names and no provenance. The unblinding key CSV is returned on this job's
output and attached to the runner's 'blind_crop_keys' dataset.
""",
        scripts.String(
            "Data_Type", optional=False, grouping="1",
            description="Choose Images via their 'Dataset' or by 'Image' IDs.",
            values=[rstring("Dataset"), rstring("Image")],
            default="Image",
        ),
        scripts.List(
            "IDs", optional=False, grouping="2",
            description="List of Dataset or Image IDs to process.",
        ).ofType(rlong(0)),
        scripts.String(
            "Mode", optional=False, grouping="3",
            description="'Annotated' preserves provenance; 'Blind' pools and "
                        "renames all crops, returning an unblinding key.",
            values=[rstring("Annotated"), rstring("Blind")],
            default="Annotated",
        ),
        scripts.String(
            "Blind_Dataset_Name", optional=True, grouping="3.1",
            description="(Blind mode) Name of the pooled output dataset.",
            default="blind_crops",
        ),
        scripts.Int(
            "Tile_Size", optional=False, grouping="4",
            min=50, max=2500, default=1024,
            description="Number of rows written per chunk (strip height).",
        ),
        version="2.0.0",
        authors=["Chris"],
        institutions=["Maastricht"],
        contact="chris.lewis@maastrichtuniversity.nl",
    )

    try:
        conn = BlitzGateway(client_obj=client)
        params = client.getInputs(unwrap=True)

        images = collect_images(conn, params)
        if not images:
            client.setOutput(
                "Message", rstring("No images with Rectangle ROIs."),
            )
            return

        if params["Mode"] == "Blind":
            dataset_name = params.get("Blind_Dataset_Name") or "blind_crops"
            robj, key_ann, message = run_blind_mode(
                conn, images, params["Tile_Size"], dataset_name,
            )
            if key_ann is not None:
                client.setOutput("Unblinding_Key", robject(key_ann))
        else:
            robj, _, message = run_annotated_mode(
                conn, images, params["Tile_Size"],
            )

        client.setOutput("Message", rstring(message))
        if robj is not None:
            client.setOutput("Result", robject(robj))
    finally:
        client.closeSession()


if __name__ == "__main__":
    run_script()
