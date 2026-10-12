"""Small helpers for binary component labeling and compact-label membership."""
import numpy as np
import mahotas as mh


def label_binary(image, connectivity, structure):
    binary = image if image.dtype == np.bool_ else image > 0
    return mh.label(binary, Bc=structure)


def labels_in(labels, selected, num_labels):
    """Membership for compact nonnegative labels returned by component labeling."""
    selected = np.asarray(selected)
    if selected.dtype.kind not in 'iu':
        return np.isin(labels, selected)
    keep = np.zeros(num_labels, dtype=bool)
    valid = selected[(selected >= 0) & (selected < num_labels)]
    keep[valid] = True
    return keep[labels]
